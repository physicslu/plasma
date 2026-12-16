"use client";

import { useMemo } from "react";
import { useI18n } from "../i18n";
import {
  OPERATOR_LOG_CATEGORIES,
  OperatorLogPanel,
  operatorLogCategoryLabel,
  type OperatorLogCategory,
  type OperatorLogEntry,
} from "../operator-ui/operator-log-panel";
import { ProductionLogFiles } from "../operator-ui/production-log-files";
import { useProductionLogEvents } from "../operator-ui/use-production-log";
import "./engineering-log-placement.css";

export type EngineeringLogCategory = OperatorLogCategory;

export type EngineeringLogEntry = {
  id: number;
  at: number;
  text: string;
  error: boolean;
  category: EngineeringLogCategory;
};

export const ENGINEERING_LOG_CATEGORIES: EngineeringLogCategory[] = OPERATOR_LOG_CATEGORIES;

export function classifyEngineeringLog(message: string): EngineeringLogCategory {
  if (
    message.startsWith("[IMG]")
    || message.startsWith("[ASSET]")
    || message.startsWith("[KEY]")
    || message.startsWith("[OPT]")
    || message.startsWith("[SERIAL]")
  ) return "DAT";
  if (
    message.startsWith("[SESSION]")
    || message.startsWith("[ENGINEERING]")
    || message.startsWith("[NET]")
    || message.startsWith("[CONNECTION]")
  ) return "NET";
  if (message.startsWith("[SITE-")) return "PPU";
  if (message.startsWith("[BATCH]")) return "BAT";
  return "SYS";
}

export function engineeringLogCategoryLabel(category: EngineeringLogCategory): string {
  return operatorLogCategoryLabel(category);
}

function engineeringLogText(entry: EngineeringLogEntry): string {
  return entry.text
    .replace(/ · read offset \d+ · length \d+/gi, " · read MAIN FLASH")
    .replace(/ · offset \d+ · length \d+/gi, " · MAIN FLASH");
}

type EngineeringLogPanelProps = {
  logs: EngineeringLogEntry[];
  onClear: () => void;
  /** The PPU this Console acts for: authorises log-file management. */
  alias?: string | null;
};

export default function EngineeringLogPanel({ logs, onClear, alias = null }: EngineeringLogPanelProps) {
  const { t } = useI18n();
  // The Controller's persisted production events, merged with this Console's
  // own lines. Clear hides both and deletes nothing.
  const controller = useProductionLogEvents();
  const allLogs = useMemo<OperatorLogEntry[]>(() => {
    const localLogs = logs
      .filter(log => !log.text.includes("[SESSION] ACTIVE ·"))
      .map(log => ({
        id: log.id,
        at: log.at,
        text: engineeringLogText(log),
        level: log.error ? "error" as const : "info" as const,
        category: log.category,
      }));
    return [...localLogs, ...controller.entries].sort((left, right) => {
      // Newest first by the instant each line was made (Controller lines carry
      // UTC, local lines the browser clock); equal instants keep id order.
      const timeOrder = (right.at ?? 0) - (left.at ?? 0);
      return timeOrder || right.id - left.id;
    });
  }, [logs, controller.entries]);


  return (
    <OperatorLogPanel
      entries={allLogs}
      number={4}
      title={t("engineeringProgramming.jobLog")}
      clearLabel={t("engineeringProgramming.clear")}
      onClear={() => { controller.clear(); onClear(); }}
      downloadFilenamePrefix="plasma-engineering"
      filterAriaLabel="Engineering log filters"
      filterItemAriaLabelPrefix="Engineering log filter"
      logAriaLabel="Engineering job log"
      className="engineeringOperatorLog"
    >
      <ProductionLogFiles alias={alias} />
    </OperatorLogPanel>
  );
}
