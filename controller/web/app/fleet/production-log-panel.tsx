"use client";

import { useMemo } from "react";
import {
  OperatorLogPanel,
  operatorLogCategoryLabel,
  type OperatorLogCategory,
  type OperatorLogEntry,
} from "../operator-ui/operator-log-panel";
import { ProductionLogFiles } from "../operator-ui/production-log-files";
import { useProductionLogEvents } from "../operator-ui/use-production-log";
import "./production-log-placement.css";

export type ProductionLogEntry = {
  id: number;
  time: string;
  level: "INFO" | "WARN" | "ERROR";
  text: string;
};

type ProductionLogPanelProps = {
  logs: ProductionLogEntry[];
  historyEntries?: OperatorLogEntry[] | null;
  /** Section number in the Console chapter order (PMode: 4. FACTORY LOG). */
  number?: number;
  title: string;
  clearLabel: string;
  onClear: () => void;
  /** The PPU this Console acts for: authorises log-file management. */
  alias?: string | null;
};

type ProductionLogClassification = {
  category: OperatorLogCategory;
  message: string;
};

function productionLogClassification(message: string): ProductionLogClassification {
  if (message.startsWith("[BAT]")) {
    return { category: "BAT", message: message.slice("[BAT]".length).trimStart() };
  }
  if (message.startsWith("[PPU]")) {
    return { category: "PPU", message: message.slice("[PPU]".length).trimStart() };
  }
  if (
    message.startsWith("[IMG]")
    || message.startsWith("[ASSET]")
    || message.startsWith("[KEY]")
    || message.startsWith("[OPT]")
    || message.startsWith("[SERIAL]")
  ) return { category: "DAT", message };
  if (
    message.startsWith("[PROVIDER]")
    || message.startsWith("[SESSION]")
    || message.startsWith("[NET]")
    || message.startsWith("[CONNECTION]")
  ) return { category: "NET", message };
  if (message.startsWith("[SITE-")) return { category: "PPU", message };
  if (message.startsWith("[FPS]")) return { category: "USR", message };
  return { category: "SYS", message };
}

export default function ProductionLogPanel({ logs, historyEntries = null, number, title, clearLabel, onClear, alias = null }: ProductionLogPanelProps) {
  // The Controller's persisted production events, merged with this Console's
  // own lines. Clear hides both and deletes nothing.
  const controller = useProductionLogEvents();
  const allLogs = useMemo<OperatorLogEntry[]>(() => {
    if (historyEntries !== null) return historyEntries;
    const localLogs = logs.map(entry => {
      const classification = productionLogClassification(entry.text);
      return {
        id: entry.id,
        text: `${entry.time}  [${operatorLogCategoryLabel(classification.category)}] ${classification.message}`,
        level: entry.level.toLowerCase() as OperatorLogEntry["level"],
        category: classification.category,
      };
    });
    return [...localLogs, ...controller.entries].sort((left, right) => {
      const timeOrder = right.text.slice(0, 8).localeCompare(left.text.slice(0, 8));
      return timeOrder || right.id - left.id;
    });
  }, [logs, controller.entries, historyEntries]);


  return (
    <OperatorLogPanel
      entries={allLogs}
      number={number}
      title={title}
      clearLabel={clearLabel}
      onClear={() => { controller.clear(); onClear(); }}
      downloadFilenamePrefix="plasma-production"
      filterAriaLabel="Production log filters"
      filterItemAriaLabelPrefix="Production log filter"
      logAriaLabel="Production batch log"
      className="productionOperatorLog"
    >
      <ProductionLogFiles alias={alias} />
    </OperatorLogPanel>
  );
}
