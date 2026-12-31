import { useRef, useState } from "react";
import type { ChangeEvent, ReactNode } from "react";
import { batchReadinessGuidanceFromLabel } from "../batch-readiness";
import type { DeviceSearchResult } from "../device-catalog-api";
import { ICPickerField, type ICPickerFieldProps } from "../devices/ic-picker-field";
import { useI18n } from "../i18n";
import { OperatorPanel, OperatorPanelToggle } from "./operator-panel";
import type { BatchTruncation, ProgrammingSource } from "../engineering/bundle-programming-api";
import { ProgrammingSourceSelector } from "./programming-source-selector";
import { droppedText, TruncationNotice } from "./truncation-notice";
import "./programming-job-controls.css";
import "./production-workflow-guidance.css";

/**
 * Console chapter that owns the Programming Job in every mode.
 *
 * The chapter order is identical in EMode and PMode:
 * 1. SYSTEM SETUP & TARGETING · 2. PROGRAMMING JOB · 3. LIVE SITE STATUS ·
 * 4. ENGINEERING JOB LOG / FACTORY LOG.
 */
export const PROGRAMMING_JOB_SECTION = 2;

export type ProgrammingJobOperation = {
  key: string;
  code: string;
  label: string;
  checked: boolean;
  disabled: boolean;
  ariaLabel?: string;
  onChange: () => void;
};

export type ProgrammingJobPolicyOption = {
  value: string;
  label: string;
};

export type ProgrammingJobPolicy = {
  repeatLabel: string;
  repeatValue: string;
  repeatDisabled: boolean;
  repeatAriaLabel: string;
  onRepeatChange: (value: string) => void;
  /**
   * Manual Repeat: wait for the operator to replace the IC after each Cycle
   * (default on). Off = same-IC Debug. Absent where the backend has no Repeat.
   */
  replaceIc?: {
    label: string;
    checked: boolean;
    disabled: boolean;
    ariaLabel: string;
    onChange: (checked: boolean) => void;
  };
  retryLabel: string;
  retryValue: string;
  retryDisabled: boolean;
  /** Managed PMode and EMode pass the canonical upper bound of 5. */
  retryMax?: number;
  retryAriaLabel: string;
  onRetryChange: (value: string) => void;
  stopLabel: string;
  stopValue: string;
  stopDisabled: boolean;
  stopAriaLabel: string;
  stopOptions: ProgrammingJobPolicyOption[];
  onStopChange: (value: string) => void;
  /** Shown under the controls, e.g. why a policy is unavailable. */
  note?: ReactNode;
  /** Live operator instructions must remain visible, not inside policy help. */
  waitingNote?: ReactNode;
};

/** Programming Image / Bundle selector; only the formal managed backend offers it. */
export type ProgrammingJobSource = {
  value: ProgrammingSource;
  disabled: boolean;
  onChange: (source: ProgrammingSource) => void;
};

export type ProgrammingJobImage = {
  name: string;
  title?: string;
  source?: string;
  hint: ReactNode;
  /** Size and format of the picked file, shown under its name. */
  details?: ReactNode;
  browseLabel: string;
  browseDisabled: boolean;
  inputDisabled: boolean;
  inputAriaLabel: string;
  /** File types offered by the picker; defaults to a binary Image. */
  accept?: string;
  onFileChange: (file: File | null, event: ChangeEvent<HTMLInputElement>) => void;
};

export function ProgrammingJobPanel({
  mode,
  title,
  collapsed,
  onToggleCollapsed,
  expandLabel,
  collapseLabel,
  targetDevice,
  onTargetChange,
  targetDisabled,
  targetPlaceholder,
  targetLabel,
  targetLevels,
  customerIc,
  fixedIcpn = null,
  profile,
  imageLabel,
  image,
  source,
  project,
  operationsLabel,
  operations,
  policyLabel,
  policy,
  startLabel,
  startDisabled,
  onStart,
  startConfirmation,
  truncation = null,
  statusLabel,
  statusValue,
  statusClassName = "",
  abortLabel,
  abortDisabled,
  onAbort,
}: {
  mode: "production" | "engineering";
  title: string;
  collapsed: boolean;
  onToggleCollapsed: () => void;
  expandLabel: string;
  collapseLabel: string;
  targetDevice: DeviceSearchResult | null;
  onTargetChange: (device: DeviceSearchResult | null) => void;
  targetDisabled: boolean;
  targetPlaceholder?: string;
  targetLabel: string;
  /** Catalog Levels offered by the IC Picker (display filter, never a gate). */
  targetLevels?: Array<1 | 2 | 3>;
  customerIc?: ICPickerFieldProps["customerIc"];
  /** An open Project names the IC; it is shown and cannot be changed. */
  fixedIcpn?: string | null;
  /**
   * Programming Profile v2: the Profile Selector (and, in EMode, its Editor),
   * between the selected IC and the rest of the Job. Part of field 2-1.
   */
  profile?: ReactNode;
  imageLabel: string;
  /** Null: the source brings no file of its own here (PMode opens a Project). */
  image: ProgrammingJobImage | null;
  source?: ProgrammingJobSource;
  /** The Project file commands, while Project is the source. */
  project?: ReactNode;
  operationsLabel: string;
  operations: ProgrammingJobOperation[];
  policyLabel: string;
  policy: ProgrammingJobPolicy;
  startLabel: string;
  startDisabled: boolean;
  /** `truncationApproval`: the plan approved for this file and these settings only. */
  onStart: (truncationApproval?: string) => void | Promise<void>;
  /** Null for Continue: only a new Batch requires confirmation. */
  startConfirmation: { identity: string; file: File | null; rows: readonly [string, string][] } | null;
  /** The finished Batch's truncation report, if its HEX file did not fit. */
  truncation?: BatchTruncation | null;
  statusLabel: string;
  statusValue: ReactNode;
  statusClassName?: string;
  abortLabel: string;
  abortDisabled: boolean;
  onAbort: () => void | Promise<void>;
}) {
  const { locale, t } = useI18n();
  const imageInputRef = useRef<HTMLInputElement>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [confirmation, setConfirmation] = useState<typeof startConfirmation>(null);
  const [approval, setApproval] = useState<BatchTruncation | null>(null);
  // An approval is valid only for the exact START that was refused.
  const [started, setStarted] = useState<{ identity: string; file: File | null } | null>(null);
  const [dismissed, setDismissed] = useState<BatchTruncation | null>(null);
  const canAccept = Boolean(started && startConfirmation && !startDisabled
    && started.identity === startConfirmation.identity && started.file === startConfirmation.file);
  const confirmationCurrent = Boolean(confirmation && startConfirmation && !startDisabled
    && confirmation.identity === startConfirmation.identity && confirmation.file === startConfirmation.file);
  function requestStart(approved: BatchTruncation | null = null) {
    if (startDisabled) return;
    if (!startConfirmation) { void onStart(); return; }
    if (dialogRef.current?.open) return;
    setApproval(approved);
    setConfirmation(startConfirmation);
    dialogRef.current?.showModal();
  }
  function confirmStart() {
    if (!dialogRef.current?.open || !confirmationCurrent) return;
    dialogRef.current.close();
    setConfirmation(null);
    setStarted(startConfirmation && { identity: startConfirmation.identity, file: startConfirmation.file });
    setDismissed(null);
    void onStart(approval?.plan_sha256);
  }
  const modeLabel = mode === "production" ? "Production" : "Engineering";
  // Single source of the Programming Job numbering for both modes: the fields
  // are sub-items of section 2, so they are 2-1 … 2-4 in EMode and PMode alike.
  const fieldNumber = (index: number) => `${PROGRAMMING_JOB_SECTION}-${index}.`;
  const statusText = typeof statusValue === "string" ? statusValue : null;
  const readinessGuidance = statusText ? batchReadinessGuidanceFromLabel(statusText, locale) : null;
  const disabledStartTitle = startDisabled && statusText !== "BATCH READY" ? readinessGuidance ?? undefined : undefined;

  return (
    <OperatorPanel
      number={PROGRAMMING_JOB_SECTION}
      title={title}
      className={`programmingJobPanel unifiedBatchControlStack ${collapsed ? "is-collapsed" : ""}`}
      ariaLabel={`${modeLabel} Programming Job`}
      actions={(
        <OperatorPanelToggle
          expanded={!collapsed}
          expandLabel={expandLabel}
          collapseLabel={collapseLabel}
          ariaLabel={`${collapsed ? "Expand" : "Collapse"} ${modeLabel} Programming Job`}
          onClick={onToggleCollapsed}
        />
      )}
    >
      {!collapsed && (
        <div className="programmingJobGrid" data-programming-job-fields={mode}>
          <div className="programmingJobField" data-programming-job-field="target">
            <strong>{fieldNumber(1)} {targetLabel}</strong>
            <ICPickerField
              key={fixedIcpn ?? ""}
              value={fixedIcpn ? null : targetDevice}
              onChange={onTargetChange}
              disabled={targetDisabled || Boolean(fixedIcpn)}
              placeholder={targetPlaceholder}
              customerIc={fixedIcpn ? { value: fixedIcpn, onChange: () => {} } : customerIc}
              levels={targetLevels}
            />
            {profile && <div className="programmingJobProfileSlot" data-programming-job-profile>{profile}</div>}
          </div>

          <div className="programmingJobField programmingJobImageField" data-programming-job-field="image">
            <strong>{fieldNumber(2)} {imageLabel}</strong>
            <div className="programmingJobImageContent">
              {source && (
                <ProgrammingSourceSelector
                  value={source.value}
                  disabled={source.disabled}
                  ariaLabel={`${modeLabel} Programming Source`}
                  onChange={next => {
                    // A file picked for one Source must never be sent as the other.
                    if (imageInputRef.current) imageInputRef.current.value = "";
                    source.onChange(next);
                  }}
                />
              )}
              {project}
              {image && <>
              <div className="programmingJobImageControl">
                <span data-image-source={image.source} title={image.title ?? image.name}>{image.name}</span>
                <button type="button" disabled={image.browseDisabled} onClick={() => imageInputRef.current?.click()}>{image.browseLabel}</button>
                <input
                  ref={imageInputRef}
                  type="file"
                  aria-label={image.inputAriaLabel}
                  accept={image.accept ?? ".bin,.hex,application/octet-stream"}
                  hidden
                  disabled={image.inputDisabled}
                  onChange={event => image.onFileChange(event.target.files?.[0] ?? null, event)}
                />
              </div>
              {image.details && <small className="programmingJobImageDetails" data-image-details>{image.details}</small>}
              <div className="programmingJobImageGuidance">
                <small className="programmingJobImageHint">{image.hint}</small>
                <small className="programmingJobImageHint">{t("programming.fileSizeLimits")}</small>
              </div>
              </>}
            </div>
          </div>

          <div className="programmingJobField" data-programming-job-field="operations">
            <strong>{fieldNumber(3)} {operationsLabel}</strong>
            <div className="programmingJobOperationChecks" role="group" aria-label={`${modeLabel} batch operations`}>
              {operations.map(operation => (
                <label key={operation.key}>
                  <input
                    type="checkbox"
                    data-programming-job-operation={operation.key}
                    aria-label={operation.ariaLabel}
                    checked={operation.checked}
                    disabled={operation.disabled}
                    onChange={operation.onChange}
                  />
                  <b>{operation.code}</b>
                  <span>{operation.label}</span>
                </label>
              ))}
            </div>
          </div>

          <div className="programmingJobField" data-programming-job-field="policy">
            <strong>{fieldNumber(4)} {policyLabel}</strong>
            <div className="programmingJobPolicyControls">
              <label>{policy.repeatLabel}<input data-programming-job-policy="repeat" aria-label={policy.repeatAriaLabel} type="number" min="1" max="10000" value={policy.repeatValue} disabled={policy.repeatDisabled} onChange={event => policy.onRepeatChange(event.target.value)} /></label>
              {policy.replaceIc && <label><input data-programming-job-policy="replace-ic" aria-label={policy.replaceIc.ariaLabel} type="checkbox" checked={policy.replaceIc.checked} disabled={policy.replaceIc.disabled} onChange={event => policy.replaceIc?.onChange(event.target.checked)} />{policy.replaceIc.label}</label>}
              <label>{policy.retryLabel}<input data-programming-job-policy="retry" aria-label={policy.retryAriaLabel} type="number" min="0" max={policy.retryMax ?? 20} value={policy.retryValue} disabled={policy.retryDisabled} onChange={event => policy.onRetryChange(event.target.value)} /></label>
              <label>{policy.stopLabel}
                <select data-programming-job-policy="stop" aria-label={policy.stopAriaLabel} value={policy.stopValue} disabled={policy.stopDisabled} onChange={event => policy.onStopChange(event.target.value)}>
                  {policy.stopOptions.map(option => <option value={option.value} key={option.value || "never"}>{option.label}</option>)}
                </select>
              </label>
            </div>
            {policy.note && <div className="programmingJobPolicyGuidance">
              <small>{t("programming.policyBrief")}</small>
              <details className="programmingJobPolicyDetails">
                <summary>{t("programming.policyDetails")}</summary>
                <small className="programmingJobPolicyNote" data-programming-job-policy="note">{policy.note}</small>
              </details>
            </div>}
            {policy.waitingNote && <small className="programmingJobPolicyNote">{policy.waitingNote}</small>}
          </div>
        </div>
      )}

      <div className="programmingJobActionBar" data-programming-job-actions={mode}>
        <button
          type="button"
          className="programmingJobStart"
          data-programming-job-action="start"
          disabled={startDisabled}
          title={disabledStartTitle}
          onClick={() => requestStart()}
        >
          ▶ {startLabel}
        </button>
        <div className={`programmingJobStatus ${statusClassName}`.trim()} data-programming-job-action="status" role="status" aria-label={statusLabel}>
          <small>{statusLabel}</small>
          <b>{statusValue}</b>
          {readinessGuidance && <span className="programmingJobStatusHint">{readinessGuidance}</span>}
        </div>
        <button type="button" className="programmingJobAbort" data-programming-job-action="abort" disabled={abortDisabled} onClick={() => void onAbort()}>■ {abortLabel}</button>
      </div>
      {truncation && truncation.plan_sha256 !== dismissed?.plan_sha256 && (
        <TruncationNotice truncation={truncation} canAccept={canAccept}
          onAccept={() => requestStart(truncation)} onCancel={() => setDismissed(truncation)} />
      )}
      <dialog ref={dialogRef} className="programmingStartConfirmation" aria-label={t("programming.confirmTitle")} onClose={() => setConfirmation(null)}>
        <h2>{t("programming.confirmTitle")}</h2>
        <dl>{confirmation?.rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
          {approval && <div data-testid="truncation-confirmation"><dt>{t("programming.truncationRow")}</dt><dd>{droppedText(approval)}</dd></div>}
        </dl>
        {confirmation && !confirmationCurrent && <p role="status">{t("programming.changed")}</p>}
        <div className="programmingConfirmationActions">
          <button type="button" onClick={() => dialogRef.current?.close()}>{t("programming.cancel")}</button>
          <button type="button" data-testid="confirm-programming-start" disabled={!confirmationCurrent} onClick={confirmStart}>{t("programming.confirmStart")}</button>
        </div>
      </dialog>
    </OperatorPanel>
  );
}
