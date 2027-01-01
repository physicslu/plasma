import { useRef, useState } from "react";
import { getProgrammingBatch, type BatchTruncation, type EffectiveProgramming, type FlashWaits, type ProgrammingBatch, type ProgrammingBatchUnit, type ProgrammingRun } from "../engineering/bundle-programming-api";
import { flashWaitsText } from "../engineering/programming-profile-editor";
import { useI18n } from "../i18n";
import { BootstrapApiError } from "../engineering/ppu-bootstrap-api";
import { loadAttemptRun, runProgressPercent, runVerdict } from "../programming/managed-programming";
import { droppedText, hex } from "./truncation-notice";
import { safeOffLabel } from "../programming/batch-statistics";
import "./programming-source-selector.css";

function verdictLabel(run: ProgrammingRun, verdict: string): string {
  if (verdict === "OUTCOME_UNKNOWN") return "OUTCOME UNKNOWN";
  if (verdict === "RUNNING") return run.state.toUpperCase();
  if (verdict === "PASS" && run.receipt?.result_note) return `PASS — ${run.receipt.result_note}`;
  return verdict;
}

type VerifiedSection = { address: number; length: number; sha256: string };

/** A HEX file is read back range by range; it has no single readback SHA256. */
function sectionList(sections: VerifiedSection[]) {
  return sections.map(({ address, length, sha256 }) => (
    <div key={address}>{hex(address)}–{hex(address + length - 1)} ({length} B) <code>{sha256}</code></div>));
}

/** What the Flash writes of this Job really ran with, as the PPU reported it. */
function flashWriteText(ran: Partial<EffectiveProgramming> | undefined): string {
  const waits = ran?.busy_poll_us == null ? null : flashWaitsText(ran as FlashWaits);
  return ran?.busy_check == null ? waits ?? "—" : `Pacing ${ran.pacing_us ?? "?"} µs · BSY check ${ran.busy_check ? "ON" : "OFF"}${waits ? ` · ${waits}` : ""}`;
}

/** The ranges the PPU read back for a HEX file; null: not a HEX file, or not verified. */
function readBack(receipt: ProgrammingRun["receipt"]): VerifiedSection[] | null {
  const step = receipt?.image_plan ? receipt.observed_steps?.verify as
    { verify_ranges?: Array<[number, number]>; readback_sha256s?: string[] } | undefined : undefined;
  return step?.verify_ranges?.map(([address, length], index) =>
    ({ address, length, sha256: step.readback_sha256s?.[index] ?? "—" })) ?? null;
}

/**
 * Shared Job progress / Receipt / Error view (EMode and PMode).
 * Shows only what the Manager run record reports; identities are never
 * truncated so they can be used for technical diagnosis.
 */
export function ProgrammingRunView({
  run,
  ariaLabel = "Programming run",
  executionInterface,
}: {
  run: ProgrammingRun;
  ariaLabel?: string;
  /** Site interface the PPU reported (e.g. "openocd", "mock"); tells a Mock result from hardware. */
  executionInterface?: string | null;
}) {
  const { verdict, reason } = runVerdict(run);
  const progress = runProgressPercent(run);
  const receipt = run.receipt;
  // Diagnostics need a complete Manager plan record.
  const plan = run.plan?.plan_id && run.plan.route && run.plan.job_binding ? run.plan : null;
  const steps = receipt?.operations ?? [];
  const sections = readBack(receipt);
  const dropped = receipt?.image_plan?.dropped ?? [];
  const droppedPart = dropped.length
    ? { dropped, dropped_bytes: dropped.reduce((total, item) => total + item.length, 0) } : null;
  return (
    <section aria-label={ariaLabel} className="ppuSiteCard programmingRunView">
      <h4 data-testid="run-outcome" data-run-verdict={verdict}>{verdictLabel(run, verdict)}</h4>
      {reason && <p data-testid="run-reason">Reason: {reason}</p>}
      <p data-testid="run-policy">
        Run {run.run_id} · PPU {run.ppu_alias} · Site {run.site_id} · attempts {run.job_submission_count} · auto retry {run.auto_retry}
      </p>
      {executionInterface !== undefined && (
        <p data-testid="run-evidence" data-run-evidence={executionInterface === "mock" ? "mock" : "ppu"}>
          {executionInterface === "mock"
            ? "MOCK RESULT · Site interface mock · not hardware evidence and never a hardware qualification"
            : `Site interface: ${executionInterface ?? "not reported"}`}
        </p>
      )}
      <ol aria-label="Programming steps">
        {run.steps.map((step, index) => <li key={`${step.step}-${index}`}>{step.step}: {step.result}</li>)}
      </ol>
      {run.job && (
        <p data-testid="run-job">
          Job {run.job.job_id ?? "—"} · {run.job.state ?? "—"}
          {progress != null ? ` · ${progress}%` : ""}
        </p>
      )}
      {receipt && (
        <dl aria-label="Programming receipt">
          <dt>Job ID</dt><dd data-testid="receipt-job"><code>{receipt.job_id ?? "—"}</code></dd>
          <dt>Operations</dt>
          <dd data-testid="receipt-operations">
            {receipt.operations ? receipt.operations.join(" → ") : receipt.operation ?? "—"}
            {receipt.operations && ` (one Job · PPU ran: ${receipt.observed_operations?.join(" → ") ?? "not reported"})`}
          </dd>
          {steps.map(step => (
            <div key={step} style={{ display: "contents" }}>
              <dt>{step[0].toUpperCase() + step.slice(1)} evidence</dt>
              <dd data-testid={`receipt-step-${step}`}>
                <code>{JSON.stringify(receipt.observed_steps?.[step] ?? null)}</code>
              </dd>
            </div>
          ))}
          <dt>Range</dt><dd data-testid="receipt-range">{receipt.range ? `${hex(receipt.range.address)} + ${receipt.range.length} B` : "—"}</dd>
          {droppedPart && <><dt>Not written (outside the Flash window)</dt>
            <dd data-testid="receipt-dropped">{droppedText(droppedPart)}</dd></>}
          <dt>Expected Image</dt><dd><code>{receipt.expected_image_sha256 ?? "—"}</code></dd>
          <dt>PPU Observed Image</dt><dd><code>{receipt.observed_image_sha256 ?? "—"}</code></dd>
          <dt>Readback SHA256</dt><dd data-testid="receipt-readback">{sections ? sectionList(sections)
            : <code>{receipt.expected_image_sha256 && receipt.operations && !receipt.operations.includes("verify")
              ? "NOT_PERFORMED" : receipt.readback_sha256 ?? "—"}</code>}</dd>
          <dt>Flash write</dt><dd data-testid="receipt-flash-write">{flashWriteText(receipt.provider_settings?.effective)}</dd>
          <dt>Verified Bytes</dt><dd data-testid="receipt-bytes">{receipt.image_plan
            ? `${receipt.bytes_verified ?? 0} / ${receipt.image_plan.sections.reduce((total, item) => total + item.length, 0)} (decoded; HEX file ${receipt.expected_image_size ?? "—"} B)`
            : `${receipt.bytes_verified ?? "—"} / ${receipt.expected_image_size ?? "—"}`}</dd>
          <dt>Resources</dt>
          <dd data-testid="receipt-resource">{receipt.resource_reuse ? "Reused" : "Activated"}</dd>
          <dt>Resource SHA256</dt>
          <dd data-testid="receipt-resource-sha"><code>{receipt.observed_resource_set_sha256 ?? "—"}</code></dd>
          <dt>Job Binding SHA256</dt>
          <dd data-testid="receipt-binding-sha"><code>{receipt.observed_job_binding_sha256 ?? "—"}</code></dd>
          <dt>SAFE_OFF</dt><dd data-testid="receipt-safe-off">{safeOffLabel(receipt.safe_off_state, receipt.safe_off)}</dd>
        </dl>
      )}
      {plan && (
        <dl aria-label="Programming plan diagnostics" data-testid="run-plan-diagnostics">
          <dt>Plan ID</dt><dd data-testid="plan-id"><code>{plan.plan_id}</code></dd>
          <dt>Route</dt><dd data-testid="plan-route">{plan.route.route_id} ({plan.route.provider} → {plan.route.profile})</dd>
          <dt>Source</dt><dd data-testid="plan-source">{plan.source}</dd>
          <dt>Planned Operations</dt><dd data-testid="plan-operation">{(plan.operations ?? [plan.operation]).join(" → ")}</dd>
          <dt>Planned Range</dt><dd>{hex(plan.job_binding.range.address)} + {plan.job_binding.range.length} B</dd>
          <dt>Plan Resource SHA256</dt><dd data-testid="plan-resource-sha"><code>{plan.resource.resource_set_sha256}</code></dd>
          <dt>Plan Job Binding SHA256</dt><dd data-testid="plan-binding-sha"><code>{plan.job_binding_sha256}</code></dd>
          <dt>Resources</dt>
          <dd data-testid="plan-activation">
            {plan.activation_required
              ? "Activation: B1 upload → B2 admit → B3 activate (no FPGA load)"
              : "Resource Reuse: the PPU verified identical Programming Resources (no B1/B2/B3, no FPGA load)"}
          </dd>
        </dl>
      )}
      {run.outcome === "OUTCOME_UNKNOWN" && (
        <div role="alert" className="ppuRegistryMessage error">
          <p>
            The device-side outcome is unknown. Nothing was resubmitted. Reconcile the PPU Job/Bootstrap state
            (and any SEALED Site) through the normal recovery procedure before programming this PPU again.
          </p>
        </div>
      )}
    </section>
  );
}


type LastCycleReceipt = NonNullable<NonNullable<NonNullable<ProgrammingBatchUnit["cycle"]>["last"]>["receipt"]> & {
  readback_sha256?: string | null;
  job_binding_sha256?: string | null;
  resource_set_sha256?: string | null;
  bytes_verified?: number | null;
  truncation?: BatchTruncation;
  result_note?: string;
  verified_sections?: VerifiedSection[];
};

function receiptTarget(batch: ProgrammingBatch, unit: ProgrammingBatchUnit) {
  const attempt = unit.attempts.filter(item => item.run_id && item.outcome != null
    && item.job_key.batch_id === batch.batch_id && item.job_key.ppu_alias === unit.ppu_alias
    && item.job_key.site_id === unit.site_id).at(-1);
  const last = unit.cycle?.last;
  // The latest settled Cycle may already be archived. Do not infer a Run
  // from the Batch outcome, or accidentally use another Site's current_run.
  if (last?.receipt?.run_id && (!attempt || (attempt.cycle_index ?? attempt.job_key.cycle ?? 0) < last.cycle_index)) {
    return last.receipt.job_id ? { runId: last.receipt.run_id, jobId: last.receipt.job_id, cycle: last.cycle_index,
      attempt: last.attempts, historical: last.receipt, outcome: last.outcome } : null;
  }
  if (!attempt?.run_id || !attempt.job_id) return null;
  const historical = last?.receipt?.run_id === attempt.run_id ? last.receipt : null;
  // Two authoritative projections for the same Run must agree.
  if (historical && historical.job_id !== attempt.job_id) return null;
  return { runId: attempt.run_id, jobId: attempt.job_id, cycle: attempt.cycle_index ?? attempt.job_key.cycle,
    attempt: attempt.attempt, historical, outcome: attempt.outcome };
}

function receiptQueryError(error: unknown) {
  if (error instanceof BootstrapApiError && error.code === "programming_batch_detail_unavailable") {
    return "programming.receiptDetailUnavailable" as const;
  }
  return error instanceof BootstrapApiError && (error.status === 401 || error.status === 403)
    ? "programming.receiptPermissionDenied" as const : "programming.receiptQueryFailed" as const;
}

/** Read-only receipt lookup for the displayed, completed Batch. No ACK or writes. */
export function ProgrammingBatchReceiptLookup({ batchId }: { batchId: string }) {
  const { t } = useI18n();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const generation = useRef(0);
  const [batch, setBatch] = useState<ProgrammingBatch | null>(null);
  const [selected, setSelected] = useState("");
  const [run, setRun] = useState<ProgrammingRun | null>(null);
  const [archived, setArchived] = useState<{ receipt: LastCycleReceipt; outcome: string | null } | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  function closeLookup() {
    generation.current++;
    setBatch(null);
    setSelected("");
    setRun(null);
    setArchived(null);
    setBusy(false);
    setMessage("");
  }
  async function openLookup() {
    closeLookup();
    const token = ++generation.current;
    dialogRef.current?.showModal();
    setBusy(true);
    try {
      const value = await getProgrammingBatch(batchId);
      if (generation.current !== token) return;
      if (value.batch_id !== batchId || value.outcome == null) {
        setMessage(t(value.batch_id !== batchId ? "programming.receiptIdentityMismatch" : "programming.receiptUnavailable"));
        return;
      }
      setBatch(value);
    } catch (error) {
      if (generation.current === token) setMessage(t(receiptQueryError(error)));
    } finally {
      if (generation.current === token) setBusy(false);
    }
  }
  async function selectReceipt(value: string) {
    setSelected(value);
    setRun(null);
    setArchived(null);
    setMessage("");
    const token = ++generation.current;
    setBusy(false);
    if (!batch || batch.batch_id !== batchId || value === "") return;
    const unit = batch.units[Number(value)];
    const target = unit ? receiptTarget(batch, unit) : null;
    if (!unit || !target) {
      setMessage(t("programming.receiptUnavailable"));
      return;
    }
    setBusy(true);
    try {
      const result = await loadAttemptRun(batch, unit.ppu_alias, unit.site_id, target.runId);
      if (generation.current !== token) return;
      if (!result || result.outcome == null || result.outcome !== target.outcome
          || result.job?.job_id !== target.jobId
          || (result.receipt && (result.receipt.job_id !== target.jobId
            || (result.receipt.site_id != null && result.receipt.site_id !== unit.site_id)))) {
        setMessage(t("programming.receiptIdentityMismatch"));
      } else if (!result.receipt) {
        setMessage(t("programming.receiptUnavailable"));
      } else setRun(result);
    } catch (error) {
      if (generation.current !== token) return;
      // Ordinary Manager Run retention can prune detail after Cycle
      // settlement. Show only the Manager's retained evidence, never a
      // fabricated full Receipt. All other errors remain unavailable.
      if (error instanceof BootstrapApiError && error.status === 404 && error.code === "programming_run_not_found") {
        if (target.historical) setArchived({ receipt: target.historical, outcome: target.outcome });
        else setMessage(t("programming.receiptUnavailable"));
      } else setMessage(t(receiptQueryError(error)));
    } finally {
      if (generation.current === token) setBusy(false);
    }
  }
  return (
    <>
      <button type="button" className="programmingOperationViewToggle" onClick={() => void openLookup()}>{t("programming.receipt")}</button>
      <dialog ref={dialogRef} className="programmingStartConfirmation" aria-label={t("programming.receipt")} onClose={closeLookup}>
        <h2>{t("programming.receipt")}</h2>
        <p>Batch {batchId}</p>
        {batch?.ppu_class === "mock" && <p>MOCK RESULT · Simulation only</p>}
        {batch && (
          <label>{t("programming.receiptSite")}
            <select value={selected} onChange={event => void selectReceipt(event.target.value)}>
              <option value="">—</option>
              {batch.units.map((unit, index) => {
                const target = receiptTarget(batch, unit);
                return <option key={`${unit.ppu_alias}/${unit.site_id}`} value={index} disabled={!target}>{unit.ppu_alias} · Site {unit.site_id}{target ? ` · Cycle ${target.cycle ?? "—"} · Attempt ${target.attempt}` : ""}</option>;
              })}
            </select>
          </label>
        )}
        {busy && <p role="status">{t("programming.receiptLoading")}</p>}
        {message && <p role="status">{message}</p>}
        {archived && <section aria-label={t("programming.receiptArchived")} data-testid="archived-receipt">
          <p>{t("programming.receiptArchived")}</p>
          <dl>
            <dt>Outcome</dt><dd>{archived.outcome ?? "—"}{archived.outcome === "PASS" && archived.receipt.result_note ? ` — ${archived.receipt.result_note}` : ""}</dd>
            {archived.receipt.truncation && <><dt>Not written (outside the Flash window)</dt><dd>{droppedText(archived.receipt.truncation)}</dd></>}
            <dt>Run ID</dt><dd>{archived.receipt.run_id ?? "—"}</dd>
            <dt>Job ID</dt><dd>{archived.receipt.job_id ?? "—"}</dd>
            <dt>Job state</dt><dd>{archived.receipt.job_state ?? "—"}</dd>
            <dt>SAFE_OFF</dt><dd>{safeOffLabel(archived.receipt.safe_off_state, archived.receipt.safe_off)}</dd>
            <dt>Job Binding</dt><dd>{archived.receipt.job_binding_confirmed ? "confirmed" : "NOT confirmed"} · {archived.receipt.job_binding_sha256 ?? "—"}</dd>
            <dt>Resource SHA256</dt><dd>{archived.receipt.resource_set_sha256 ?? "—"}</dd>
            <dt>Readback SHA256</dt><dd data-testid="archived-readback">{archived.receipt.verified_sections
              ? sectionList(archived.receipt.verified_sections) : archived.receipt.readback_sha256 ?? "—"}</dd>
            <dt>Verified Bytes</dt><dd>{archived.receipt.bytes_verified ?? "—"}</dd>
          </dl>
        </section>}
        {run && <ProgrammingRunView run={run} executionInterface={batch?.ppu_class === "mock" ? "mock" : undefined} />}
        <div className="programmingConfirmationActions"><button type="button" onClick={() => dialogRef.current?.close()}>{t("programming.cancel")}</button></div>
      </dialog>
    </>
  );
}
