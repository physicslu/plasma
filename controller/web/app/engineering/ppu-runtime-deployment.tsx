"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { setManagerPpuLifecycle, type ManagerRegistryEntry } from "./ppu-registry-api";
import { reconcileSubmission, registerPlan, type PendingSubmission } from "./ppu-ui-state";
import {
  admitManagerPpuBundle,
  installManagerPpuBundle,
  appendManagerPpuBootstrapChunk,
  bytesToBase64,
  commitManagerPpuBootstrapUpload,
  createManagerPpuBootstrapUpload,
  getManagerPpuBootstrap,
  isMissingBootstrapCapabilityRoute,
  enrollManagerPpuBootstrap,
  parseSha256Sidecar,
  runManagerPpuPlatformPsLoopback,
  sha256Hex,
  startManagerPpuBootstrapDeployment,
  type AdmittedBundle,
  type BootstrapDeploymentRecord,
  type ManagerBootstrapStatus,
  type PlatformPsLoopbackPayload,
} from "./ppu-bootstrap-api";

const CHUNK_BYTES = 1024 * 1024;

type Props = {
  entry: ManagerRegistryEntry;
  // Re-read the authoritative Manager registry after Register.
  onRegistryChanged?: () => Promise<void> | void;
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
  onRegistryChanged,
}: Props) {
  const alias = entry.alias ?? "";
  const [status, setStatus] = useState<ManagerBootstrapStatus | null>(null);
  const [platformCapability, setPlatformCapability] = useState<"checking" | "supported" | "unsupported">("checking");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<"pair" | "deploy" | "bundle" | "b3" | "loopback" | "register" | null>(null);
  // An Update whose POST response was lost: UNKNOWN until the PPU's own
  // deployment record resolves it. In-memory only; never a resend authority.
  const [pendingSubmission, setPendingSubmission] = useState<PendingSubmission | null>(null);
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
  const [loopback, setLoopback] = useState<PlatformPsLoopbackPayload | null>(null);

  const refresh = useCallback((quiet = false): Promise<void> => {
    if (!alias) return Promise.resolve();
    // Manual refresh, the operation's follow-up read and polling share one
    // request. A slow older response must not overwrite a newer snapshot.
    if (statusRead.current) return statusRead.current;
    if (!quiet) setLoading(true);
    const read = (async () => {
      try {
        const next = await getManagerPpuBootstrap(alias);
        setStatus(next);
        setLastDeployment(next.bootstrap.deployment);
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
        if (isMissingBootstrapCapabilityRoute(reason)) {
          setPlatformCapability("unsupported");
          setStatusError(null);
        } else {
          setPlatformCapability("supported");
          setStatusError(reason instanceof Error ? reason.message : "PPU Bootstrap unavailable");
        }
      } finally {
        if (!quiet) setLoading(false);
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
  // Every settled status makes the PPU verify all installed Bundles, so a
  // settled PPU is read on open, after an operation and by Refresh Status only.
  const unsettled = statusError !== null || pendingSubmission !== null || deploymentInFlight
    || operationState === "DEPLOYMENT" || operationState === "BOOTING";
  useEffect(() => {
    if (!unsettled || busy === "deploy" || busy === "bundle") return;
    const timer = window.setInterval(() => { void refresh(true); }, 3000);
    return () => window.clearInterval(timer);
  }, [refresh, busy, unsettled]);
  const forceDeployment = operationState === "RECOVERY";
  const recoveryRequired = forceDeployment || deployment?.state === "recovery_required";
  const firstInstall = runtime?.state === "runtime_absent";
  const canEnroll = Boolean(alias && status && !deploymentInFlight && busy === null);
  const canClaimTicket = Boolean(canEnroll && /^[0-9a-f]{64}$/.test(engineeringTicket.trim()));
  const canLoopback = Boolean(
    alias
    && pairing?.paired
    && pairing.device_match
    && runtime?.state === "runtime_active"
    && busy === null,
  );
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
        ? `Update submission reconciled: the PPU accepted transaction ${resolved.transactionId}. Its record is authoritative.`
        : "Update submission reconciled: the PPU never accepted it. Nothing was installed; you may start Update again.");
    }, 0);
    return () => window.clearTimeout(timer);
  }, [pendingSubmission, status]);

  const inventory = authenticatedIdentity ? bootstrap?.inventory ?? null : null;
  const plan = registerPlan({
    lifecycle: entry.lifecycle,
    paired: Boolean(pairing?.paired),
    deviceAuthenticated: authenticatedIdentity,
    inventory,
    recoveryRequired,
    deploymentInFlight,
  });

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
      setError(reason instanceof Error ? `Register refused: ${reason.message}` : "Register refused");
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
        setNotice("Press and hold the PPU enrollment button for 3 seconds, then select Complete Enrollment.");
        return;
      }
      setButtonEnrollment("idle");
      setEngineeringTicket("");
      setNotice(result.controller_mode === "RECOVERY_ONLY"
        ? `Enrolled (generation ${result.controller_generation}) in RECOVERY_ONLY: ${(result.recovery_blockers ?? []).join(", ")}. Complete recovery before normal writes.`
        : `This Control Station now controls the PPU (generation ${result.controller_generation}). No token is needed for normal use.`);
      await refresh(true);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "PPU enrollment failed");
    } finally {
      setBusy(null);
    }
  }

  async function runLoopback() {
    if (!canLoopback) return;
    setBusy("loopback");
    setError(null);
    setNotice(null);
    setLoopback(null);
    try {
      const result = await runManagerPpuPlatformPsLoopback(alias);
      setLoopback(result);
      setNotice("Platform PS Loop Test passed through the active Runtime.");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Platform PS Loop Test failed");
    } finally {
      setBusy(null);
    }
  }

  async function deploy() {
    if (!canDeploy || !kit) return;
    setBusy("deploy");
    setError(null);
    setNotice(null);
    setLoopback(null);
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
        throw new Error(`Update submission outcome UNKNOWN (${reason instanceof Error ? reason.message : "no response"}). Observing the PPU transaction record; do not resubmit.`);
      }
      setLastDeployment(receipt.deployment);
      setNotice(`PPU Platform Release update accepted by Bootstrap. Transaction: ${receipt.deployment.transaction_id}. Observe status for the final outcome.`);
      await refresh(true);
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
      setNotice(`Bundle admitted only (not installed/activated). Transaction: ${receipt.deployment.transaction_id}`);
      await refresh(true);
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
        ? `Install and FPGA load queued. Transaction: ${receipt.deployment.transaction_id}`
        : `Install queued (no FPGA load). Transaction: ${receipt.deployment.transaction_id}`);
      await refresh(true);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Bundle install failed");
    } finally {
      setBusy(null);
    }
  }

  return (
    <section className="ppuSiteCard ppuPlatformCard" aria-label="PPU Platform Release">
      {platformCapability !== "supported" ? (
        <section className="ppuPlatformCapabilityBoundary" aria-label="Platform maintenance capability">
          <div>
            <small>CAPABILITY</small>
            <h3>Platform Maintenance</h3>
            <p>
              {platformCapability === "unsupported"
                ? "This PPU profile does not expose the Bootstrap / Platform maintenance route. Programming Registration and observed Site topology remain separate capabilities."
                : "Checking whether the selected PPU exposes the Bootstrap / Platform maintenance route."}
            </p>
          </div>
          <div className="ppuPlatformSummaryActions">
            <span className="ppuPlatformStatusPill">{platformCapability === "unsupported" ? "Not Supported" : "Checking"}</span>
            <button className="ppuSiteButton" type="button" disabled={loading || busy !== null} onClick={() => void refresh()}>
              {loading ? "Checking..." : "Refresh Status"}
            </button>
          </div>
        </section>
      ) : (
        <>
      {statusError && (
        <div className="ppuPlatformAlert" data-tone="warning" role="status">
          <strong>Reconnecting — current Platform status unavailable</strong>
          <span>{statusError}. Waiting for the authoritative status; do not resubmit an unknown operation.</span>
        </div>
      )}
      {error && (
        <div className="ppuPlatformAlert" data-tone="danger" role="alert">
          <strong>Platform operation error</strong>
          <span>{error}</span>
        </div>
      )}
      {notice && (
        <div className="ppuPlatformAlert" data-tone="neutral" role="status">
          <strong>Platform workflow updated</strong>
          <span>{notice}</span>
        </div>
      )}
      {operationState && <p className="ppuRegistryMessage" data-operation-state={operationState} role="status">PPU Operation State: <strong>{operationState}</strong>{bootstrap?.operation?.reason ? ` (${bootstrap.operation.reason})` : ""}</p>}
      {(operationState === "PROGRAMMING" || operationState === "DEPLOYMENT" || operationState === "BOOTING") && <p className="ppuRegistryMessage warning" role="status">Platform Release update waits until this PPU is IDLE.</p>}
      {forceDeployment && <p className="ppuRegistryMessage error" role="alert">PPU is in RECOVERY. Update performs an explicit Force Deployment: the same verified installer repairs the Runtime even if it is absent or broken. Seals, unresolved outcomes and hardware safety are never cleared by it.</p>}

      <section className="ppuPlatformSection" aria-labelledby="platform-summary-heading">
        <header className="ppuPlatformSectionHeader">
          <div>
            <small>STATUS</small>
            <h4 id="platform-summary-heading">Platform Summary</h4>
            <p>Bootstrap, Runtime, device identity, and maintenance authorization for the selected PPU. Last checked: {checkedAt ?? "—"}; use Refresh Status to check again.</p>
          </div>
          <div className="ppuPlatformSummaryActions">
            <span className="ppuPlatformStatusPill" data-tone={pairing?.paired && pairing.device_match ? "success" : "warning"}>
              {pairing?.paired && pairing.device_match ? "Maintenance paired"
                : pairing?.authentication === "UNAVAILABLE" ? "Authenticated status unavailable" : "Maintenance required"}
            </span>
            <button className="ppuSiteButton" type="button" disabled={loading || busy !== null} onClick={() => void refresh()}>
              {loading ? "Checking..." : "Refresh Status"}
            </button>
          </div>
        </header>
        <dl className="ppuPlatformSummaryGrid">
          <div className="ppuPlatformMetric">
            <dt>Platform Release</dt>
            <dd>{platformReleaseIdentity(status)}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Runtime State</dt>
            <dd>{stateLabel(runtime?.state)}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Runtime Version</dt>
            <dd>{runtime?.product_version ?? "Not installed"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Bootstrap State</dt>
            <dd>{stateLabel(bootstrap?.bootstrap.state)}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Bootstrap Version</dt>
            <dd>{bootstrap?.bootstrap.version ?? "Unavailable"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Runtime Commit</dt>
            <dd className="ppuPlatformMonoValue">{runtime?.git_sha ?? "—"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Device ID</dt>
            <dd className="ppuPlatformMonoValue">{bootstrap?.identity.device_id ?? "Unavailable"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Hardware Profile</dt>
            <dd>{hardwareTarget ? "Authenticated device declaration" : "Not verified"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Board</dt>
            <dd>{hardwareTarget?.board ?? "Unknown"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>FPGA Part</dt>
            <dd>{hardwareTarget?.fpga_part ?? "Unknown"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Package Target</dt>
            <dd>{hardwareTarget?.platform ?? "Unknown"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Hardware Revision</dt>
            <dd>{authenticatedIdentity ? bootstrap?.identity.hardware_revision ?? "Unknown" : "Unknown"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Installed Runtime Target</dt>
            <dd>{runtime?.target ?? "Unknown"}</dd>
          </div>
          <div className="ppuPlatformMetric">
            <dt>Maintenance Authorization</dt>
            <dd>{pairing?.paired && pairing.device_match ? "Paired" : "Required"}</dd>
          </div>
        </dl>
        <p className="ppuPlatformSectionNote">Hardware Profile is the authenticated device-local target declaration, not a measurement of fitted Site hardware. Installed Runtime identity comes from the release manifest; it does not by itself prove running-service readiness or FPGA qualification.</p>
      </section>

      <section className="ppuPlatformSection" aria-labelledby="platform-register-heading">
        <header className="ppuPlatformSectionHeader">
          <div>
            <small>PRIMARY OPERATION</small>
            <h4 id="platform-register-heading">Register</h4>
            <p>Verifies device identity by physical-presence enrollment, then readiness and compatibility, then registers the PPU with the Manager. A ready PPU is never reinstalled.</p>
          </div>
          <span className="ppuPlatformStatusPill" data-tone={plan.next === "registered" ? "success" : plan.next === "blocked" ? "danger" : "warning"}>
            {plan.next === "registered" ? "Registered" : plan.next === "blocked" ? "Not Ready" : "Action Required"}
          </span>
        </header>
        <ol className="ppuPlatformSummaryGrid" aria-label="Register steps">
          {plan.steps.map(step => (
            <li key={step.key} className="ppuPlatformMetric" data-state={step.state}>
              <strong>{step.label}: {step.state === "done" ? "Done" : step.state === "blocked" ? "Blocked" : "Pending"}</strong>
              <span>{step.detail}</span>
            </li>
          ))}
        </ol>
        <p className="ppuPlatformSectionNote" role="status">{plan.reason}</p>
        <button className="operatorButton" data-variant="primary" type="button"
          disabled={busy !== null || !status || plan.next === "blocked" || plan.next === "registered" || (plan.next === "enroll" && !canEnroll)}
          onClick={() => void register()}>
          {busy === "register" || busy === "pair" ? "Registering..."
            : plan.next === "enroll" ? (buttonEnrollment === "idle" ? "Register — Start PPU Button Enrollment" : "Register — Complete Enrollment")
              : "Register"}
        </button>
      </section>

      <section className="ppuPlatformSection ppuPlatformRuntimeDeployment" aria-labelledby="platform-runtime-deployment-heading">
        <header className="ppuPlatformSectionHeader">
          <div>
            <small>PRIMARY OPERATION</small>
            <h4 id="platform-runtime-deployment-heading">Update</h4>
            <p>One PPU Release package installs, updates or repairs the Platform. Identical components are reused; only differing or damaged ones change.</p>
          </div>
        </header>
        <div className="ppuPlatformDeploymentForm">
          <label className="operatorField ppuPlatformFileField">
            <span>PPU Release Package (plasma-z2-ps-kit-*.tar.gz)</span>
            <input type="file" disabled={busy !== null} onChange={event => setKit(event.target.files?.[0] ?? null)} />
          </label>
          <button className="operatorButton ppuPlatformDeployButton" data-variant="primary" type="button" disabled={!canDeploy} onClick={() => void deploy()}>
            {busy === "deploy" ? `Updating${uploadProgress == null ? "" : ` ${uploadProgress}%`}` : forceDeployment ? "Force Deployment" : "Update"}
          </button>
        </div>
        {pendingSubmission && <p className="ppuRegistryMessage warning" role="status">Submission outcome UNKNOWN for upload {pendingSubmission.uploadId}. Update stays blocked until the PPU deployment record resolves it.</p>}
        <p className="ppuPlatformSectionNote">
          Accepted is not Successful: the PPU transaction record below is authoritative. The current update authority deploys the verified PS Kit through the installed Bootstrap, including its release-owned control plane, and preserves existing rollback/recovery gates. Programming Logic, including FPGA bitstreams and ICPN-selected Python logic, is a separate lifecycle.
        </p>
      </section>

      <section className="ppuPlatformDeploymentStatus" aria-label="Platform deployment status" data-tone={deploymentTone}>
        <div>
          <small>PLATFORM DEPLOYMENT</small>
          <strong>{reconnecting ? "Reconnecting" : stateLabel(deployment?.state)}</strong>
          {reconnecting && observedDeployment && <span>Last observed: {stateLabel(observedDeployment.state)} (not current)</span>}
        </div>
        <div>
          <small>TRANSACTION</small>
          <span className="ppuPlatformMonoValue">{observedDeployment?.transaction_id ?? "No deployment transaction"}</span>
        </div>
        {b3FpgaLoad?.requested === true && (
          <div>
            <small>FPGA LOAD</small>
            <span className="ppuPlatformMonoValue">
              {String(b3FpgaLoad.result)} · {String(b3FpgaLoad.fpga_image_id)} · {String(b3FpgaLoad.identity)}
            </span>
          </div>
        )}
        {b3Result?.runtime_site_readmission === "REQUIRED" && (
          <p className="ppuRegistryMessage">Runtime Site re-admission is required after the FPGA reload.</p>
        )}
        {observedDeployment?.error_code && <p className="ppuRegistryMessage error">{observedDeployment.error_code}</p>}
        {observedDeployment?.error && <p className="ppuRegistryMessage error">{observedDeployment.error}</p>}
      </section>
      <section className="ppuPlatformSection" aria-labelledby="platform-inventory-heading">
        <header className="ppuPlatformSectionHeader">
          <div>
            <small>OBSERVATION</small>
            <h4 id="platform-inventory-heading">Platform Inventory</h4>
            <p>Installed, Integrity, Running, Active and Qualified are separate claims. Qualification is never inferred from installation.</p>
          </div>
        </header>
        {!inventory ? (
          <p className="ppuPlatformSectionNote">Inventory is shown only for a MAC-authenticated status of the enrolled PPU.</p>
        ) : inventory.state === "UNAVAILABLE" ? (
          <p className="ppuRegistryMessage warning">Inventory unavailable: {inventory.detail}</p>
        ) : (
          <>
            <table className="ppuPlatformInventoryTable" aria-label="Platform component inventory">
              <thead><tr><th>Component</th><th>Version</th><th>Installed</th><th>Integrity</th><th>Running</th><th>Active</th><th>Qualified</th></tr></thead>
              <tbody>
                {(inventory.components ?? []).map(item => (
                  <tr key={item.id}>
                    <td>{item.id}</td>
                    <td className="ppuPlatformMonoValue">{item.version ?? "—"}</td>
                    <td>{item.installed ? "Yes" : "No"}</td>
                    <td>{item.integrity}</td>
                    <td>{typeof item.running === "boolean" ? (item.running ? "Yes" : "No") : item.running}</td>
                    <td>{item.id === "fpga-image" ? `${item.active ? "Yes" : "No"} · loaded ${String(item.loaded ?? "UNKNOWN")}` : item.active ? "Yes" : "No"}</td>
                    <td>{item.qualification}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <ul aria-label="Compatibility checks">
              {(inventory.compatibility ?? []).map(item => (
                <li key={item.check}>{item.check}: <strong>{item.result}</strong></li>
              ))}
            </ul>
            <p className="ppuPlatformSectionNote">
              Declared target {inventory.hardware?.declared.target ? `${inventory.hardware.declared.target.board} / ${inventory.hardware.declared.target.fpga_part}` : "Unknown"};
              observed CPU {inventory.hardware?.observed.cpu_architecture ?? "Unknown"}; Sites: design capacity {inventory.hardware?.sites.design_capacity ?? 8}, physically installed {inventory.hardware?.sites.physically_installed ?? "UNKNOWN"}.
            </p>
          </>
        )}
      </section>

      <details className="ppuPlatformSection ppuPlatformAdvanced">
        <summary>Advanced Engineering Diagnostics</summary>
        <section className="ppuPlatformSection" aria-label="Update inputs (advanced)">
          <p className="ppuPlatformSectionNote">Optional producer SHA-256 sidecar and the identity written on a first install.</p>
          <div className="ppuPlatformDeploymentForm">
          <label className="operatorField ppuPlatformFileField">
            <span>SHA-256 Sidecar</span>
            <input type="file" disabled={busy !== null} onChange={event => setSidecar(event.target.files?.[0] ?? null)} />
          </label>
          {firstInstall && <><label className="operatorField">
            <span>PPU ID</span>
            <input value={ppuId} disabled={busy !== null} onChange={event => setPpuId(event.target.value)} />
          </label>
          <label className="operatorField">
            <span>Facility ID</span>
            <input value={facilityId} disabled={busy !== null} onChange={event => setFacilityId(event.target.value)} />
          </label>
          <label className="operatorField ppuPlatformDisplayNameField">
            <span>Display Name</span>
            <input value={displayName} disabled={busy !== null} onChange={event => setDisplayName(event.target.value)} />
          </label></>}
          </div>
        </section>
      <div className="ppuPlatformActionGrid">
        <section className="ppuPlatformSection ppuPlatformMaintenance" aria-labelledby="platform-maintenance-heading">
          <header className="ppuPlatformSectionHeader">
            <div>
              <small>MAINTENANCE</small>
              <h4 id="platform-maintenance-heading">Local PPU Enrollment</h4>
              <p>Connect this Control Station to the PPU by physical presence. No token is typed for normal use.</p>
            </div>
          </header>
          <div className="ppuPlatformMaintenanceControls">
            {buttonEnrollment === "idle" ? (
              <button className="operatorButton" data-variant="primary" type="button" disabled={!canEnroll} onClick={() => void enroll({ entry: "button", step: "start" })}>
                {busy === "pair" ? "Requesting..." : "Enroll with PPU Button"}
              </button>
            ) : (
              <button className="operatorButton" data-variant="primary" type="button" disabled={!canEnroll} onClick={() => void enroll({ entry: "button", step: "claim" })}>
                {busy === "pair" ? "Completing..." : "Complete Enrollment"}
              </button>
            )}
            <label className="operatorField">
              <span>Engineering / SD rescue ticket (development)</span>
              <input
                type="password"
                autoComplete="off"
                value={engineeringTicket}
                disabled={busy !== null}
                placeholder="64-hex ticket from plasma-enroll arm or plasma-enroll.json"
                onChange={event => setEngineeringTicket(event.target.value)}
              />
            </label>
            <button className="operatorButton" type="button" disabled={!canClaimTicket} onClick={() => void enroll({ entry: "ticket", ticket: engineeringTicket.trim() })}>
              Claim Ticket
            </button>
          </div>
          <p className="ppuPlatformSectionNote">Enrollment authorizes Platform maintenance and replaces any previous controller of this PPU. It does not register the PPU for managed programming operations.</p>
        </section>

        <section className="ppuPlatformSection ppuPlatformLoopback" aria-labelledby="platform-loopback-heading">
          <div className="ppuPlatformLoopbackAction">
            <header className="ppuPlatformSectionHeader">
              <div>
                <small>DIAGNOSTIC</small>
                <h4 id="platform-loopback-heading">Platform PS Loop Test</h4>
                <p>Runs the active Runtime PS loopback through the Platform maintenance admission path. Programming Registration is not required.</p>
              </div>
            </header>
            <button className="operatorButton" data-variant="primary" type="button" disabled={!canLoopback} onClick={() => void runLoopback()}>
              {busy === "loopback" ? "Testing PS..." : "Run PS Loop Test"}
            </button>
            {!pairing?.paired && <p className="ppuPlatformSectionNote">Platform maintenance pairing is required before this diagnostic can run.</p>}
            {pairing?.paired && runtime?.state !== "runtime_active" && <p className="ppuPlatformSectionNote">The Runtime must be active before PS Loop Test can run.</p>}
          </div>

          <aside className="ppuPlatformLoopbackResult" aria-label="Platform PS Loop Test result" data-state={loopback ? "pass" : "empty"}>
            {loopback ? (
              <>
                <header>
                  <span className="ppuPlatformStatusPill" data-tone="success">PASS</span>
                  <strong>Loop Test Result</strong>
                </header>
                <dl>
                  <div><dt>PPU RTT</dt><dd>{loopback.loopback.ppu_rtt_ms ?? "—"} ms</dd></div>
                  <div><dt>Manager RTT</dt><dd>{loopback.manager.manager_rtt_ms} ms</dd></div>
                  <div><dt>Context</dt><dd>{loopback.manager.context}</dd></div>
                  <div><dt>Source</dt><dd>{loopback.loopback.source}</dd></div>
                  <div className="wide"><dt>Test ID</dt><dd>{loopback.loopback.test_id}</dd></div>
                </dl>
              </>
            ) : (
              <div className="ppuPlatformLoopbackEmpty">
                <strong>No test result yet</strong>
                <span>{!pairing?.paired ? "Platform maintenance pairing is required before this diagnostic can run." : "Run the PS Loop Test to capture diagnostic evidence."}</span>
              </div>
            )}
          </aside>
        </section>
      </div>

      <section className="ppuPlatformSection" aria-labelledby="platform-bundle-admission-heading">
        <header className="ppuPlatformSectionHeader">
          <div>
            <small>BUNDLE ADMISSION ONLY</small>
            <h4 id="platform-bundle-admission-heading">User Bundle v3</h4>
            <p>Upload your own verified Bundle v3 Packages. Admission does not install, execute or load FPGA.</p>
          </div>
        </header>
        <div className="ppuPlatformDeploymentForm">
          <label className="operatorField ppuPlatformFileField">
            <span>Bundle v3 ZIP (max 32 MiB)</span>
            <input type="file" accept=".zip" disabled={busy !== null}
              onChange={event => setBundleFile(event.target.files?.[0] ?? null)} />
          </label>
          <button className="operatorButton ppuPlatformDeployButton" type="button"
            disabled={!canAdmitBundle} onClick={() => void admitBundle()}>
            {busy === "bundle" ? `Admitting${uploadProgress == null ? "" : ` ${uploadProgress}%`}` : "Verify & Admit Bundle (No Install)"}
          </button>
        </div>
        <p className="ppuPlatformSectionNote">Each step is authorized by you as the paired owner for this exact file SHA-256; no per-Bundle pre-approval is needed. Admission produces a Receipt only. Format, integrity, Target, FPGA qualification and device locks are still enforced by the PPU.</p>
        <div className="ppuPlatformDeploymentForm">
          <button className="operatorButton" type="button"
            disabled={!canInstallBundle} onClick={() => void installBundle(false)}>
            {busy === "b3" ? "Submitting" : "Install Only"}
          </button>
          <button className="operatorButton ppuPlatformDeployButton" type="button"
            disabled={!canInstallBundle} onClick={() => void installBundle(true)}>
            {busy === "b3" ? "Submitting" : "Install and Load FPGA"}
          </button>
        </div>
        <p className="ppuPlatformSectionNote">Install and Load FPGA reloads the PL through the PPU&apos;s protected Root Entry after Runtime Job quiesce, then makes this Bundle the Active Set only if Identity passes. Sites need re-admission afterwards. No DUT operation.</p>
      </section>

      </details>
        </>
      )}
    </section>
  );
}
