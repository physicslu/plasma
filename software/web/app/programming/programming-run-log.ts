import type { ProgrammingBatch, ProgrammingRun } from "../engineering/bundle-programming-api";
import { runVerdict } from "./managed-programming";
import { safeOffLabel, type SafeOffState } from "./batch-statistics";

const hex = (value: number) => `0x${value.toString(16).toUpperCase().padStart(8, "0")}`;

/** Shared Manager observation text; each mode keeps its own Log severity and dedupe key. */
export function timeSyncLogLines(batch: ProgrammingBatch) {
  return Object.entries(batch.time_sync ?? {}).map(([alias, observation]) => ({
    alias,
    text: `[TIME SYNC] PPU ${alias} · ${observation.status} · ${observation.service ?? "service unknown"}${
      observation.after_offset_ms == null ? "" : ` · offset ${observation.after_offset_ms} ms`}${
      observation.warning_code ? ` · ${observation.warning_code}` : ""} · ${observation.elapsed_ms} ms`,
    failed: observation.status !== "SYNCED" && observation.status !== "CORRECTED",
  }));
}

/** SAFE_OFF as the Manager receipt reports it; never inferred from a PASS. */
export function safeOffLogLabel(safeOff: boolean | null | undefined, finished: boolean,
  state?: SafeOffState | string | null): string {
  return safeOffLabel(state, safeOff, finished);
}

/**
 * The traceable record of one Manager programming run, as Log lines.
 *
 * EMode (Engineering Job Log) and PMode (Factory Log) both write these, so the
 * Log is the single on-screen operation record: Run ID, Job ID, verdict,
 * reason, SAFE_OFF and the identities the PPU confirmed. It is a summary of
 * the Manager run record, never the full JSON Receipt; the Manager keeps that.
 * Each caller appends its own PPU / Site label to every line, so the lines do
 * not repeat the target themselves.
 */
export function programmingRunLogLines(
  run: ProgrammingRun,
  options: { executionInterface?: string | null } = {},
): string[] {
  const { verdict, reason } = runVerdict(run);
  const receipt = run.receipt;
  const finished = run.outcome != null;
  const lines = [
    `[RUN] ${verdict.replace("_", " ")}${reason ? ` · ${reason}` : ""} · Run ${run.run_id} · Job ${receipt?.job_id ?? run.job?.job_id ?? "—"}`
      + ` · SAFE_OFF ${safeOffLogLabel(receipt?.safe_off, finished, receipt?.safe_off_state)}`
      + ` · attempts ${run.job_submission_count} · auto retry ${run.auto_retry}`,
  ];
  if (run.steps.length) {
    lines.push(`[STEPS] ${run.steps.map(step => `${step.step}: ${step.result}`).join(" · ")}`);
  }
  if (receipt) {
    const operations = receipt.operations
      ? `${receipt.operations.join(" → ")} (one Job · PPU ran: ${receipt.observed_operations?.join(" → ") ?? "not reported"})`
      : receipt.operation ?? "—";
    lines.push(
      `[RECEIPT] Job ${receipt.job_id ?? "—"} · Operations ${operations}`
      + ` · Range ${receipt.range ? `${hex(receipt.range.address)} + ${receipt.range.length} B` : "—"}`
      + ` · Resources ${receipt.resource_reuse ? "Reused" : "Activated"}`
      + ` · Verified ${receipt.bytes_verified ?? "—"} / ${receipt.expected_image_size ?? "—"} B`
      + ` · Readback SHA256 ${receipt.readback_sha256 ?? "—"}`,
    );
    lines.push(
      `[RECEIPT] Resource SHA256 ${receipt.observed_resource_set_sha256 ?? "—"}`
      + ` · Job Binding SHA256 ${receipt.observed_job_binding_sha256 ?? "—"}`,
    );
  }
  if (options.executionInterface !== undefined) {
    lines.push(options.executionInterface === "mock"
      ? "[EVIDENCE] MOCK RESULT · Site interface mock · not hardware evidence and never a hardware qualification"
      : `[EVIDENCE] Site interface: ${options.executionInterface ?? "not reported"}`);
  }
  return lines;
}
