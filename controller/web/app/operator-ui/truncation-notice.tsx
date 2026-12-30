import type { BatchTruncation } from "../engineering/bundle-programming-api";
import { useI18n } from "../i18n";

export const hex = (value: number) => `0x${value.toString(16).toUpperCase().padStart(8, "0")}`;

/** The parts of a HEX file outside the Flash window, as the PPU reported them. */
export function droppedText({ dropped, dropped_bytes }: Pick<BatchTruncation, "dropped" | "dropped_bytes">): string {
  return `${dropped_bytes} B · ${dropped.map(({ address, length }) =>
    `${hex(address)}–${hex(address + length - 1)} (${length} B)`).join(", ")}`;
}

/**
 * A HEX file with bytes outside the Flash window: refused before any erase, or
 * programmed without them after the operator's explicit approval.
 */
export function TruncationNotice({ truncation, canAccept, onAccept, onCancel }: {
  truncation: BatchTruncation;
  /** False once the file or any setting differs from the refused START. */
  canAccept: boolean;
  onAccept: () => void;
  onCancel: () => void;
}) {
  const { t } = useI18n();
  return (
    <div className="warning engineeringOperationWarning" role="alert" data-testid="truncation-notice"
      data-truncation={truncation.accepted ? "accepted" : "required"}>
      <span>
        <b>{truncation.accepted ? "TRUNCATED" : "TRUNCATION REQUIRED"}</b>{" · "}
        {t(truncation.accepted ? "programming.truncated" : "programming.truncationRequired")}{" "}
        <span data-testid="truncation-dropped">{droppedText(truncation)}</span>
        {!truncation.accepted && !canAccept && <>{" "}{t("programming.truncationChanged")}</>}
      </span>
      {!truncation.accepted && <>
        <button type="button" data-testid="truncation-accept" disabled={!canAccept} onClick={onAccept}>
          {t("programming.truncationAccept")}
        </button>
        <button type="button" data-testid="truncation-cancel" onClick={onCancel}>{t("programming.cancel")}</button>
      </>}
    </div>
  );
}
