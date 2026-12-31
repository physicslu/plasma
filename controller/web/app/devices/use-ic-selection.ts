"use client";

import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { searchDevices, type DeviceSearchResponse, type DeviceSearchResult } from "../device-catalog-api";
import { readSearchHistory, saveSearchHistory, rememberSearch, removeSearch } from "./search-history";

const EMPTY_RESULTS: Pick<DeviceSearchResponse, "results" | "local_results" | "total_count"> = {
  results: [], local_results: [], total_count: 0,
};

export function useICSelection({
  levels, pageSize, compact = false, initialQuery = "", selectedLabel = "",
  disabled = false, initialHistoryOpen = !compact, onQueryChange,
}: {
  levels: Array<1 | 2 | 3>;
  pageSize: number;
  compact?: boolean;
  initialQuery?: string;
  selectedLabel?: string;
  disabled?: boolean;
  initialHistoryOpen?: boolean;
  onQueryChange?: (query: string) => void;
}) {
  const [query, setQuery] = useState(initialQuery);
  const [searchResult, setSearchResult] = useState(EMPTY_RESULTS);
  const [pageOffset, setPageOffset] = useState(0);
  const [selected, setSelected] = useState<DeviceSearchResult | null>(null);
  const [sizeOf, setSizeOf] = useState<{ levels: string; size: number } | null>(null);
  const [sizeAttempt, setSizeAttempt] = useState(0);
  const [sizeFailure, setSizeFailure] = useState<{ request: string; error: string } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<string[]>([]);
  const [historyOpen, setHistoryOpen] = useState(initialHistoryOpen);
  const [historyIndex, setHistoryIndex] = useState(-1);
  const [open, setOpen] = useState(false);
  const request = useRef<AbortController | null>(null);
  const levelKey = levels.join(",");
  const stableLevels = useMemo(() => levelKey.split(",").map(Number) as Array<1 | 2 | 3>, [levelKey]);
  // The total of the levels on the screen; the answer for others does not count.
  const sizeRequest = `${levelKey}#${sizeAttempt}`;
  const catalogSize = sizeOf?.levels === levelKey ? sizeOf.size : null;
  const catalogSizeError = catalogSize === null && sizeFailure?.request === sizeRequest ? sizeFailure.error : null;
  const catalogSizeLoading = !compact && catalogSize === null && catalogSizeError === null;
  const showHistory = !disabled && historyOpen && !query.trim();

  useEffect(() => {
    const timer = window.setTimeout(() => setHistory(readSearchHistory()), 0);
    return () => window.clearTimeout(timer);
  }, []);

  useEffect(() => {
    if (compact) return;
    const controller = new AbortController();
    void searchDevices("", { limit: 1, levels: stableLevels, signal: controller.signal })
      .then(payload => {
        if (!controller.signal.aborted) setSizeOf({ levels: levelKey, size: payload.catalog_size });
      })
      .catch(sizeError => {
        if (!controller.signal.aborted) setSizeFailure({
          request: sizeRequest,
          error: sizeError instanceof Error ? sizeError.message : String(sizeError),
        });
      });
    return () => controller.abort();
  }, [compact, levelKey, sizeRequest, stableLevels]);

  useEffect(() => {
    const normalized = query.trim();
    if (disabled || !normalized || (compact && normalized === selectedLabel)) return;
    const controller = new AbortController();
    request.current = controller;
    const timer = window.setTimeout(async () => {
      setLoading(true);
      setError(null);
      try {
        const payload = await searchDevices(normalized, {
          limit: pageSize, offset: pageOffset, levels: stableLevels, signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setSearchResult(payload);
        setSizeOf({ levels: levelKey, size: payload.catalog_size });
      } catch (searchError) {
        if (controller.signal.aborted) return;
        setSearchResult(EMPTY_RESULTS);
        setError(searchError instanceof Error ? searchError.message : "Device search failed");
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }, compact ? 160 : 180);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
      if (request.current === controller) request.current = null;
    };
  }, [compact, disabled, levelKey, pageOffset, pageSize, query, selectedLabel, stableLevels]);

  function resetSearch() {
    request.current?.abort();
    setSearchResult(EMPTY_RESULTS);
    setPageOffset(0);
    setSelected(null);
    setError(null);
    setLoading(false);
  }

  function changePage(offset: number) {
    request.current?.abort();
    setSelected(null);
    setSearchResult(previous => ({ ...previous, results: [], local_results: [] }));
    setPageOffset(offset);
    setLoading(true);
    setError(null);
  }

  function persistHistory(next: string[]) {
    if (disabled) return;
    setHistory(next);
    saveSearchHistory(next);
    setHistoryIndex(-1);
  }

  function confirmSearch(value: string) {
    if (disabled || !value.trim()) return;
    persistHistory(rememberSearch(readSearchHistory(history), value));
    setHistoryOpen(false);
  }

  function updateQuery(value: string) {
    if (disabled) return;
    if (value !== query) resetSearch();
    setQuery(value);
    setHistoryIndex(-1);
    setHistoryOpen(!value.trim());
    setOpen(true);
    onQueryChange?.(value);
  }

  function chooseHistory(value: string) {
    updateQuery(value);
    confirmSearch(value);
  }

  function focusSearch() {
    if (disabled) return;
    setHistory(readSearchHistory(history));
    setHistoryOpen(true);
    setHistoryIndex(-1);
    setOpen(true);
  }

  function closeSearch() {
    setHistoryOpen(false);
    setHistoryIndex(-1);
    setOpen(false);
  }

  function onSearchKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (disabled || event.nativeEvent.isComposing) return;
    if (event.key === "Escape") {
      closeSearch();
    } else if (!query.trim() && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      event.preventDefault();
      setHistoryOpen(true);
      if (history.length) setHistoryIndex(index => event.key === "ArrowDown"
        ? (index + 1) % history.length
        : (index <= 0 ? history.length - 1 : index - 1));
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (query.trim()) confirmSearch(query);
      else if (showHistory && historyIndex >= 0 && history[historyIndex]) chooseHistory(history[historyIndex]);
    }
  }

  function choose(device: DeviceSearchResult) {
    // Only a fresh official Catalog result can be selected; MRU is a query hint.
    if (disabled || loading || !searchResult.results.includes(device)) return false;
    if (device.catalog_level !== undefined && !stableLevels.includes(device.catalog_level)) return false;
    if (compact) {
      settle(device.icpn ?? device.identifier);
    } else {
      confirmSearch(device.icpn ?? device.identifier);
      setSelected(device);
    }
    return true;
  }

  /** Close the compact field on one chosen name. */
  function settle(label: string) {
    confirmSearch(label);
    resetSearch();
    setQuery(label);
    closeSearch();
  }

  return {
    query, searchResult, pageOffset, selected, catalogSize, catalogSizeLoading, catalogSizeError,
    retryCatalogSize: () => setSizeAttempt(attempt => attempt + 1), loading, error, history,
    historyIndex, showHistory, open, updateQuery, resetSearch, changePage, choose, settle,
    chooseHistory, focusSearch, closeSearch, onSearchKeyDown,
    clearHistory: () => persistHistory([]),
    deleteHistory: (item: string) => persistHistory(removeSearch(readSearchHistory(history), item)),
  };
}
