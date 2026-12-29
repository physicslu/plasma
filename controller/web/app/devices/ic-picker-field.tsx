"use client";

import { useId } from "react";
import { useI18n } from "../i18n";
import type { DeviceSearchResult } from "../device-catalog-api";
import { useICSelection } from "./use-ic-selection";
import "./ic-picker-field.css";

export type ICPickerFieldProps = {
  value: DeviceSearchResult | null;
  onChange: (device: DeviceSearchResult | null) => void;
  disabled?: boolean;
  placeholder?: string;
  /** Catalog Levels offered; display filter only, never an execution gate. */
  levels?: Array<1 | 2 | 3>;
  /** Also offer the ICs of the local list. Only an ICPN: such an IC has no Catalog facts. */
  customerIc?: { value: string | null; onChange: (icpn: string | null) => void };
};

export function ICPickerField({
  value,
  onChange,
  disabled = false,
  placeholder = "Search admitted ICPN...",
  levels = [2, 3],
  customerIc,
}: ICPickerFieldProps) {
  const { locale } = useI18n();
  const zh = locale === "zh-TW";
  const historyId = useId();
  const selectedLabel = value?.icpn ?? value?.identifier ?? customerIc?.value ?? "";
  const { query, searchResult: { results, local_results }, loading, open, error, history,
    historyIndex, showHistory, updateQuery, choose, settle, chooseHistory, focusSearch,
    closeSearch, onSearchKeyDown, clearHistory, deleteHistory } = useICSelection({
    levels,
    pageSize: 8, compact: true, initialQuery: selectedLabel, selectedLabel, disabled,
    onQueryChange: text => {
      if (text === selectedLabel) return;
      onChange(null);
      customerIc?.onChange(null);
    },
  });
  const customerResults = customerIc ? local_results ?? [] : [];

  return (
    <div className="icPicker" data-selected={selectedLabel ? "true" : "false"} onBlur={event => {
      if (!event.currentTarget.contains(event.relatedTarget)) closeSearch();
    }}>
      <div className="icPickerInput">
        <input
          type="text"
          value={query}
          disabled={disabled}
          autoComplete="off"
          placeholder={placeholder}
          aria-label="Target IC"
          onFocus={focusSearch}
          onClick={() => { if (!query.trim()) focusSearch(); }}
          onKeyDown={onSearchKeyDown}
          aria-controls={showHistory ? historyId : undefined}
          aria-describedby={showHistory && historyIndex >= 0 ? historyId + "-active" : undefined}
          onChange={event => updateQuery(event.target.value)}
        />
        <span aria-hidden="true">{loading ? "…" : "⌄"}</span>
      </div>
      {showHistory && (
        <div className="icPickerMenu icPickerHistory" id={historyId} role="group" aria-label={zh ? "最近搜尋紀錄" : "Recent searches"}>
          <div className="icPickerHistoryRow">
            <b>{zh ? "最近搜尋紀錄" : "Recent searches"} · {history.length}/10</b>
            <button type="button" disabled={!history.length} onClick={clearHistory}>{zh ? "清除全部" : "Clear all"}</button>
          </div>
          {!history.length && <span>{zh ? "沒有搜尋紀錄" : "No recent searches"}</span>}
          {history.map((item, index) => (
            <div className="icPickerHistoryRow" key={item}>
              <button type="button" aria-current={historyIndex === index ? "true" : undefined}
                id={historyIndex === index ? historyId + "-active" : undefined}
                onClick={() => chooseHistory(item)}>{item}</button>
              <button type="button" aria-label={zh ? `刪除搜尋紀錄 ${item}` : `Remove search ${item}`}
                onClick={() => deleteHistory(item)}>×</button>
            </div>
          ))}
        </div>
      )}
      {!disabled && open && error && <div className="icPickerMenu" role="alert">{error}</div>}
      {!disabled && open && results.length + customerResults.length > 0 && !showHistory && (
        <div className="icPickerMenu" role="listbox" aria-label="Target IC search results">
          {results.map(device => (
            <button
              type="button"
              role="option"
              aria-selected={value?.identifier === device.identifier && value?.vendor === device.vendor}
              key={`${device.vendor}:${device.identifier}`}
              onMouseDown={event => event.preventDefault()}
              onClick={() => {
                if (!choose(device)) return;
                customerIc?.onChange(null);
                onChange(device);
              }}
            >
              <b>{device.icpn ?? device.identifier}</b>
              <span>{device.vendor} · {device.family}</span>
              <small>
                L{device.catalog_level} · Exact ICPN · {device.backend.mapping_status === "mapped" ? "OCD Mapped" : device.backend.mapping_status}
              </small>
            </button>
          ))}
          {customerResults.map(({ record }) => (
            <button
              type="button"
              role="option"
              aria-selected={customerIc?.value === record.identifier}
              key={`customer:${record.vendor}:${record.identifier}`}
              onMouseDown={event => event.preventDefault()}
              onClick={() => { settle(record.identifier); onChange(null); customerIc?.onChange(record.identifier); }}
            >
              <b>{record.identifier}</b>
              <span>{record.vendor} · {record.family}</span>
              <small>CUSTOMER IC / UNVERIFIED</small>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
