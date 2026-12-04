"use client";

import { useEffect, useId, useMemo, useState } from "react";
import { readSearchHistory, saveSearchHistory, rememberSearch, removeSearch } from "./search-history";
import { useI18n } from "../i18n";
import {
  searchDevices,
  type DeviceSearchResponse,
  type DeviceSearchResult,
} from "../device-catalog-api";
import "./devices.css";

export type ICSelectorUsage = "lookup" | "picker";
type CatalogLevelFilter = "all" | 1 | 2 | 3;

export type ICSelectorProps = {
  usage?: ICSelectorUsage;
  onSelect?: (device: DeviceSearchResult) => void;
};

function humanizeStatus(value: string | null): string {
  if (!value) return "—";
  return value.replaceAll("_", " ").replace(/\b\w/g, letter => letter.toUpperCase());
}

function statusClass(value: string | null): string {
  if (
    value === "mapped"
    || value === "engineering_verified"
    || value === "verified"
    || value === "passed"
    || value === "family_ready"
    || value?.startsWith("verified_")
  ) return "verified";
  if (value === "rejected" || value === "failed" || value === "blocked") return "failed";
  return "pending";
}

type OpenOcdTagState = "mapped" | "candidate" | "no_mapping" | "rejected" | "unknown";

/** Display projection only: source candidates never change Production routing. */
function openOcdTagState(device: DeviceSearchResult): OpenOcdTagState {
  if (device.backend.mapping_status === "mapped") return "mapped";
  if (device.backend.mapping_status === "rejected") return "rejected";
  if (device.backend.mapping_status !== "no_mapping") return "unknown";
  if (
    !device.backend.target_config
    && device.catalog.scope === "production_admitted"
    && device.backend_candidate?.status === "research_only"
    && device.backend_candidate.production_mapping_status === "no_mapping"
    && device.backend_candidate.executable === false
    && device.backend_candidate.production_binding_authorized === false
    && device.backend_candidate.hardware_runtime_ready === false
    && device.backend_candidate.family === device.family
  ) return "candidate";
  return "no_mapping";
}

function openOcdConfigLabel(status: OpenOcdTagState, zh: boolean): string {
  if (status === "mapped") return zh ? "PLASMA CFG · 已綁定" : "PLASMA CFG · Bound";
  if (status === "candidate") return zh ? "PLASMA CFG · 研究候選（未綁定）" : "PLASMA CFG · Research candidate (not bound)";
  if (status === "rejected") return zh ? "PLASMA CFG · 已拒絕" : "PLASMA CFG · Rejected";
  if (status === "unknown") return zh ? "PLASMA CFG · 未知狀態" : "PLASMA CFG · Unknown status";
  return zh ? "PLASMA CFG · 未綁定" : "PLASMA CFG · Not bound";
}

function softwareQualificationClass(state: string | undefined): string {
  if (state === "SUPPORTED") return "verified";
  if (state === "UNSUPPORTED") return "failed";
  if (state === "CANDIDATE" || state === "BLOCKED") return "pending";
  return "unmapped";
}

function softwareQualificationLabel(state: string | undefined, zh: boolean): string {
  return state ?? (zh ? "未提供" : "Unavailable");
}

function catalogLevelLabel(level: 1 | 2 | 3): string {
  if (level === 1) return "L1 · Programming Candidate";
  if (level === 2) return "L2 · Programmable";
  return "L3 · PLASMA Verified";
}

function cardLevelLabel(level: 1 | 2 | 3): string {
  if (level === 1) return "L1 Candidate";
  if (level === 2) return "L2 Programmable";
  return "L3 Verified";
}

function catalogLevelClass(level: 1 | 2 | 3): string {
  if (level === 1) return "pending";
  if (level === 2) return "programmable";
  return "verified";
}

function formatFlashBytes(value: number): string {
  if (value % (1024 * 1024) === 0) return `${value / (1024 * 1024)} MiB`;
  if (value % 1024 === 0) return `${value / 1024} KiB`;
  return `${value} bytes`;
}

function manufacturerPartLabel(status: string | null, zh: boolean): string {
  if (status === "verified" || status === "engineering_verified" || status?.startsWith("verified_")) {
    return zh ? "原廠料號 · 已確認" : "Manufacturer part · Confirmed";
  }
  if (status === "rejected" || status === "failed" || status === "blocked") {
    return zh ? "原廠料號 · 未確認" : "Manufacturer part · Not confirmed";
  }
  return zh ? "原廠料號 · 待確認" : "Manufacturer part · Pending";
}

function physicalValidationLabel(kind: "PPU" | "Socket", status: string, zh: boolean): string {
  if (status === "family_ready") {
    return `${kind} Ready · Family Ready`;
  }
  if (status === "no_evidence" || status === "not_verified") {
    return `${kind} ${zh ? "未驗證" : "Not verified"}`;
  }
  if (status === "engineering_verified" || status === "verified" || status === "passed") {
    return kind === "PPU" ? "PPU Ready · HIL" : "Socket Ready";
  }
  if (status === "rejected" || status === "failed" || status === "blocked") {
    return `${kind} · ${zh ? "驗證未通過" : "Verification failed"}`;
  }
  return `${kind} · ${humanizeStatus(status)}`;
}

function physicalValidationDetail(status: string, zh: boolean): string {
  if (status === "family_ready") return zh ? "Family Ready · 共用燒錄演算法推導，尚未逐顆實機測試" : "Family Ready · Algorithm-family-derived; no per-ICPN hardware test";
  if (status === "no_evidence" || status === "not_verified") return zh ? "未實機測試" : "Not hardware-tested";
  if (status === "engineering_verified" || status === "verified" || status === "passed") return zh ? "實機測試通過" : "Hardware test passed";
  if (status === "rejected" || status === "failed" || status === "blocked") return zh ? "實機測試未通過" : "Hardware test failed";
  return humanizeStatus(status);
}

function shortRevision(value: string | null): string {
  return value ? value.slice(0, 12) : "—";
}

function voltageRange(value?: { min: number; max: number }): string {
  if (!value) return "—";
  return `${value.min}–${value.max} V`;
}

function formatClock(
  value: { manufacturer_min: number | null; manufacturer_max: number | null; manufacturer_recommended: number | null; status: string } | undefined,
  zh: boolean,
): string {
  if (!value) return zh ? "此介面未定義 Debug Clock" : "No debug clock defined for this interface";
  if (
    value.manufacturer_min === null
    && value.manufacturer_max === null
    && value.manufacturer_recommended === null
  ) {
    return zh ? "原廠文件未明確指定" : "Not specified by manufacturer";
  }
  const parts = [];
  if (value.manufacturer_min !== null) parts.push(`min ${value.manufacturer_min.toLocaleString()} Hz`);
  if (value.manufacturer_max !== null) parts.push(`max ${value.manufacturer_max.toLocaleString()} Hz`);
  if (value.manufacturer_recommended !== null) parts.push(`recommended ${value.manufacturer_recommended.toLocaleString()} Hz`);
  return parts.join(" · ");
}

const SEARCH_PAGE_SIZE = 30;
const EMPTY_RESULTS: Pick<DeviceSearchResponse, "results" | "local_results" | "total_count"> = {
  results: [], local_results: [], total_count: 0,
};

export function ICSelector({ usage = "lookup", onSelect }: ICSelectorProps) {
  const { locale } = useI18n();
  const zh = locale === "zh-TW";
  const [query, setQuery] = useState("");
  const [levelFilter, setLevelFilter] = useState<CatalogLevelFilter>("all");
  const [searchResult, setSearchResult] = useState(EMPTY_RESULTS);
  const [pageOffset, setPageOffset] = useState(0);
  const [selected, setSelected] = useState<DeviceSearchResult | null>(null);
  const [catalogSize, setCatalogSize] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<string[]>([]);
  const [historyOpen, setHistoryOpen] = useState(usage === "lookup");
  const [historyIndex, setHistoryIndex] = useState(-1);
  const historyId = useId();
  const showHistory = historyOpen && !query.trim();
  const { results, total_count: totalCount } = searchResult;
  const localResults = usage === "lookup" ? (searchResult.local_results ?? []) : [];
  const levels: Array<1 | 2 | 3> = useMemo(() => usage === "picker"
    ? [2, 3]
    : levelFilter === "all" ? [1, 2, 3] : [levelFilter], [levelFilter, usage]);

  useEffect(() => {
    const timer = window.setTimeout(() => setHistory(readSearchHistory()), 0);
    return () => window.clearTimeout(timer);
  }, []);

  function persistHistory(next: string[]) {
    setHistory(next);
    saveSearchHistory(next);
    setHistoryIndex(-1);
  }

  function confirmSearch(value: string) {
    if (!value.trim()) return;
    persistHistory(rememberSearch(readSearchHistory(history), value));
    setHistoryOpen(false);
  }

  function chooseHistory(value: string) {
    updateQuery(value);
    confirmSearch(value);
  }

  useEffect(() => {
    const controller = new AbortController();
    void searchDevices("", { limit: 1, levels, signal: controller.signal })
      .then(payload => setCatalogSize(payload.catalog_size))
      .catch(() => undefined);
    return () => controller.abort();
  }, [levels]);

  useEffect(() => {
    const normalized = query.trim();
    if (!normalized) return;

    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setLoading(true);
      setError(null);
      try {
        const payload = await searchDevices(normalized, {
          limit: SEARCH_PAGE_SIZE,
          offset: pageOffset,
          levels,
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setSearchResult(payload);
        setCatalogSize(payload.catalog_size);
      } catch (searchError) {
        if (controller.signal.aborted) return;
        setSearchResult(EMPTY_RESULTS);
        setError(searchError instanceof Error ? searchError.message : "Device search failed");
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }, 180);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [levels, pageOffset, query]);

  function updateQuery(value: string) {
    setQuery(value);
    setHistoryIndex(-1);
    setHistoryOpen(!value.trim());
    resetSearch();
  }

  function updateLevelFilter(value: CatalogLevelFilter) {
    setLevelFilter(value);
    resetSearch();
  }

  function resetSearch() {
    setSearchResult(EMPTY_RESULTS);
    setPageOffset(0);
    setSelected(null);
    setError(null);
    setLoading(false);
  }

  function choose(device: DeviceSearchResult) {
    setSelected(device);
    confirmSearch(device.icpn ?? device.identifier);
    onSelect?.(device);
  }

  return (
    <section className="icSelector" data-usage={usage}>
      <div className="icSelectorSearchPanel">
        <div className="icSelectorSearchHead">
          <div>
            <p className="icSelectorEyebrow">ICPN CATALOG · CUSTOMER VISIBLE · L1–L3</p>
            <h1>IC Selector</h1>
            <p>
              {zh
                ? "搜尋 L1–L3 的 exact commercial ICPN；L0 Research Inventory 不對一般 User 顯示。"
                : "Search customer-visible L1–L3 exact commercial ICPNs. Internal Level 0 Research Inventory is not exposed."}
            </p>
          </div>
          <div className="icSelectorCatalogMeta">
            <span>{zh ? "目前可見 ICPNs" : "Visible ICPNs"}</span>
            <b>{catalogSize?.toLocaleString() ?? "—"}</b>
            <small>{usage === "picker"
              ? (zh ? "Job Picker · L2/L3" : "Job Picker · L2/L3")
              : levelFilter === "all" ? "L1–L3" : `L${levelFilter}`}
            </small>
          </div>
        </div>

        {usage === "lookup" && (
          <div className="icSelectorLevelFilters" role="group" aria-label={zh ? "Catalog Level 篩選" : "Catalog Level filter"}>
            {([
              ["all", zh ? "全部 L1–L3" : "All L1–L3"],
              [1, "L1 Candidate"],
              [2, "L2 Programmable"],
              [3, "L3 Verified"],
            ] as Array<[CatalogLevelFilter, string]>).map(([value, label]) => (
              <button
                type="button"
                key={String(value)}
                className={levelFilter === value ? "active" : ""}
                aria-pressed={levelFilter === value}
                onClick={() => updateLevelFilter(value)}
              >
                {label}
              </button>
            ))}
          </div>
        )}

        <div className="icSelectorSearchControl" onBlur={event => {
          if (!event.currentTarget.contains(event.relatedTarget)) setHistoryOpen(false);
        }}>
        <label className="icSelectorSearchBox">
          <span>ICPN / Vendor / Family</span>
          <input
            autoComplete="off"
            autoFocus={usage === "lookup"}
            value={query}
            onChange={event => updateQuery(event.target.value)}
            onFocus={() => {
              setHistory(readSearchHistory(history));
              setHistoryOpen(true);
              setHistoryIndex(-1);
            }}
            onClick={() => { if (!query.trim()) setHistoryOpen(true); }}
            onKeyDown={event => {
              if (event.nativeEvent.isComposing) return;
              if (event.key === "Escape") {
                setHistoryOpen(false);
                setHistoryIndex(-1);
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
            }}
            aria-controls={showHistory ? historyId : undefined}
            aria-describedby={showHistory && historyIndex >= 0 ? historyId + "-active" : undefined}
            placeholder="STM32F103C8T6 / STM32F4 / STMicroelectronics ..."
            aria-label="Search admitted ICPN"
          />
          <em>
            {loading
              ? (zh ? "搜尋中…" : "Searching…")
              : (zh
                  ? (totalCount > 0
                      ? `顯示 ${(pageOffset + 1).toLocaleString()}–${(pageOffset + results.length).toLocaleString()} / 共 ${totalCount.toLocaleString()} 筆`
                      : "顯示 0 / 共 0 筆")
                  : (totalCount > 0
                      ? `Showing ${(pageOffset + 1).toLocaleString()}–${(pageOffset + results.length).toLocaleString()} / ${totalCount.toLocaleString()}`
                      : "Showing 0 / 0"))}
          </em>
        </label>
        {showHistory && (
          <div className="icSelectorHistory" id={historyId} role="group" aria-label={zh ? "最近搜尋紀錄" : "Recent searches"}>
            <div className="icSelectorHistoryHead">
              <span>{zh ? "最近搜尋紀錄" : "Recent searches"} · {history.length}/10</span>
              <button type="button" disabled={!history.length} onClick={() => persistHistory([])}>{zh ? "清除全部" : "Clear all"}</button>
            </div>
            {!history.length && <p>{zh ? "沒有搜尋紀錄" : "No recent searches"}</p>}
            {history.map((item, index) => (
              <div className="icSelectorHistoryRow" key={item}>
                <button type="button" className={historyIndex === index ? "active" : ""}
                  aria-current={historyIndex === index ? "true" : undefined}
                  id={historyIndex === index ? historyId + "-active" : undefined}
                  onClick={() => chooseHistory(item)}>{item}</button>
                <button type="button" aria-label={zh ? `刪除搜尋紀錄 ${item}` : `Remove search ${item}`}
                  onClick={() => persistHistory(removeSearch(readSearchHistory(history), item))}>×</button>
              </div>
            ))}
          </div>
        )}
        </div>

        {error && <div className="icSelectorError" role="alert">{error}</div>}

        {!query.trim() && (
          <div className="icSelectorEmpty">
            {zh
              ? (usage === "picker"
                  ? "Job Picker 只顯示 L2/L3；L1 Candidate 不可直接建立燒錄 Job。"
                  : "一般 IC Selector 顯示 L1–L3；L0 Research Inventory 僅供內部研究。")
              : (usage === "picker"
                  ? "Job Picker exposes L2/L3 only; L1 candidates cannot create programming jobs."
                  : "The general IC Selector exposes L1–L3. Level 0 Research Inventory is internal-only.")}
          </div>
        )}

        {query.trim() && !loading && !error && results.length === 0 && localResults.length === 0 && (
          <div className="icSelectorEmpty">
            {zh ? "目前選取的 Catalog Level 中找不到符合的 ICPN。" : "No matching ICPN exists in the selected Catalog Levels."}
          </div>
        )}

        <div className="icSelectorResults" role="list">
          {localResults.map(item => <div className="icSelectorResult" role="listitem" key={`local:${item.record.vendor}:${item.record.identifier}`}>
            <div className="icSelectorIdentity"><strong>{item.record.identifier}</strong><span>{item.link_status === "PENDING_OFFICIAL" ? (zh ? "客戶自建 · 等待官方發布" : "CUSTOMER · PENDING OFFICIAL") : (zh ? "客戶自建 · 未驗證" : "CUSTOMER · UNVERIFIED")} · r{item.revision}</span></div>
            <div className="icSelectorTaxonomy"><b>{item.record.vendor}</b><span>{item.record.family}</span><span>{item.record.package}</span></div>
            <div className="icSelectorStatusStack"><span>{zh ? "客戶 Profile · 不代表官方 L2/L3 或燒錄授權" : "Customer Profile · No official L2/L3 or Job admission"}</span></div>
          </div>)}
          {results.map(device => {
            const active = selected?.vendor === device.vendor && selected?.identifier === device.identifier;
            return (
              <button
                type="button"
                className={`icSelectorResult ${active ? "selected" : ""}`}
                key={`${device.vendor}:${device.identifier}`}
                onClick={() => choose(device)}
                role="listitem"
              >
                <div className="icSelectorIdentity">
                  <strong>{device.icpn ?? device.identifier}</strong>
                </div>
                <div className="icSelectorTaxonomy">
                  <b>{device.vendor}</b>
                  <span>{device.family}</span>
                  {device.subfamily && <span>{device.subfamily}</span>}
                </div>
                <div className="icSelectorStatusStack icSelectorStatusRow">
                  <span className="unmapped" data-ic-badge="origin">{zh ? "官方 IC" : "Official IC"}</span>
                  <span className={catalogLevelClass(device.catalog_level)} data-ic-badge="level">
                    {cardLevelLabel(device.catalog_level)}
                  </span>
                  <span className={statusClass(device.physical_validation.ppu_status)} data-ic-badge="ppu"
                    title={physicalValidationDetail(device.physical_validation.ppu_status, zh)}>
                    {physicalValidationLabel("PPU", device.physical_validation.ppu_status, zh)}
                  </span>
                  <span className={statusClass(device.physical_validation.socket_status)} data-ic-badge="socket"
                    title={physicalValidationDetail(device.physical_validation.socket_status, zh)}>
                    {physicalValidationLabel("Socket", device.physical_validation.socket_status, zh)}
                  </span>
                </div>
              </button>
            );
          })}
        </div>

        {totalCount > SEARCH_PAGE_SIZE && (
          <nav className="icSelectorPagination" aria-label={zh ? "ICPN 搜尋分頁" : "ICPN search pagination"}>
            <button
              type="button"
              disabled={loading || pageOffset === 0}
              onClick={() => {
                setSelected(null);
                setPageOffset(Math.max(0, pageOffset - SEARCH_PAGE_SIZE));
              }}
            >
              {zh ? "← 上一頁" : "← Previous"}
            </button>
            <span>
              {zh
                ? `第 ${Math.floor(pageOffset / SEARCH_PAGE_SIZE) + 1} / ${Math.ceil(totalCount / SEARCH_PAGE_SIZE)} 頁`
                : `Page ${Math.floor(pageOffset / SEARCH_PAGE_SIZE) + 1} / ${Math.ceil(totalCount / SEARCH_PAGE_SIZE)}`}
            </span>
            <button
              type="button"
              disabled={loading || pageOffset + results.length >= totalCount}
              onClick={() => {
                setSelected(null);
                setPageOffset(pageOffset + SEARCH_PAGE_SIZE);
              }}
            >
              {zh ? "下一頁 →" : "Next →"}
            </button>
          </nav>
        )}
      </div>

      <aside className="icSelectorDetail" aria-live="polite">
        {selected ? (
          <>
            <p className="icSelectorEyebrow">SELECTED CUSTOMER-VISIBLE ICPN</p>
            <h2>{selected.icpn ?? selected.identifier}</h2>
            <span className="icSelectorKind">{selected.vendor} · {selected.family}{selected.subfamily ? ` · ${selected.subfamily}` : ""}</span>
            {selected.linked_customer_profile && <p className="icSelectorKind">{zh ? "客戶自訂 Profile" : "CUSTOMER PROFILE"} · {selected.linked_customer_profile.profile_id} · r{selected.linked_customer_profile.local_revision} · {zh ? "未驗證" : "UNVERIFIED"}</p>}

            <section className="icSelectorProfileSection" data-profile-section="device">
              <div className="icSelectorProfileHead">
                <span>01</span>
                <div>
                  <h3>{zh ? "IC Information" : "IC Information"}</h3>
                  <p>
                    {selected.programming_qualification?.data_only_publication
                      ? (zh ? "Catalog 已發布來源資料；未提供的原廠規格保持未知" : "Published Catalog source data; unavailable manufacturer specifications remain unknown")
                      : selected.manufacturer_device_basic_profile
                      ? (zh ? "ST 官方 Product Selector / eStore 基本規格" : "Basic specifications from official ST Product Selector / eStore")
                      : selected.nxp_manufacturer_device_profile
                        ? (zh ? "NXP 官方單料號規格；未知欄位不推估，不代表燒錄資格" : "NXP exact-part evidence; unknown fields are not inferred or programming-qualified")
                        : selected.microchip_ic_information
                          ? (zh ? `Microchip 原廠 MCP 精確料號${selected.microchip_ic_information.source.pdf_revision ? ` + ${selected.microchip_ic_information.source.pdf_revision} 文件證據` : " + 上游 Driver／DEVID 證據"}；Catalog L${selected.catalog_level}，Programming ${selected.programming_qualification?.state ?? "UNKNOWN"}` : `Microchip official MCP exact part${selected.microchip_ic_information.source.pdf_revision ? ` + ${selected.microchip_ic_information.source.pdf_revision} document evidence` : " + upstream Driver/DEVID evidence"}; Catalog L${selected.catalog_level}, Programming ${selected.programming_qualification?.state ?? "UNKNOWN"}`)
                          : (zh ? "基本身分來自 Catalog；Manufacturer Device Basic Profile 尚未建立" : "Catalog identity only; Manufacturer Device Basic Profile is not available")}
                  </p>
                </div>
              </div>
              <dl>
                <div><dt>Package</dt><dd>{selected.package ?? "—"}</dd></div>
                <div><dt>Pin Count</dt><dd>{selected.pin_count ?? "—"}</dd></div>
                <div><dt>Flash</dt><dd>{selected.flash_size ?? "—"}</dd></div>
                <div><dt>RAM</dt><dd>{selected.manufacturer_device_basic_profile?.ram_size ?? selected.nxp_manufacturer_device_profile?.ram_size ?? selected.microchip_ic_information?.ram_size ?? "—"}</dd></div>
                <div>
                  <dt>{zh ? "工作 VDD" : "Operating VDD"}</dt>
                  <dd>{selected.manufacturer_device_basic_profile
                    ? voltageRange(selected.manufacturer_device_basic_profile.operating_vdd_v)
                    : selected.microchip_ic_information
                        ? (zh ? "PARTIAL（家族資料，未確認料號工作電壓）" : "PARTIAL (family only; exact working voltage unknown)")
                        : voltageRange(selected.nxp_manufacturer_device_profile?.operating_vdd_v ?? undefined)}</dd>
                </div>
                <div>
                  <dt>{zh ? "工作溫度" : "Operating Temperature"}</dt>
                  <dd>{selected.manufacturer_device_basic_profile
                    ? `${selected.manufacturer_device_basic_profile.operating_temperature_c.min}–${selected.manufacturer_device_basic_profile.operating_temperature_c.max} °C`
                    : selected.nxp_manufacturer_device_profile
                      ? `${selected.nxp_manufacturer_device_profile.operating_temperature_c.min}–${selected.nxp_manufacturer_device_profile.operating_temperature_c.max} °C`
                      : (selected.temperature_grade ?? "—")}</dd>
                </div>
              </dl>
            </section>

            <section className="icSelectorProfileSection" data-profile-section="programming">
              <div className="icSelectorProfileHead">
                <span>02</span>
                <div>
                  <h3>{zh ? "Programming" : "Programming"}</h3>
                  <p>{zh ? "Programming Qualification、燒錄介面、電氣條件、Flash geometry 與程序" : "Programming qualification, interfaces, electrical conditions, Flash geometry, and flow"}</p>
                </div>
              </div>

              <dl>
                <div data-production-cfg-binding><dt title="PLASMA Production CFG Binding">CFG Binding</dt><dd>{openOcdConfigLabel(openOcdTagState(selected), zh)}{openOcdTagState(selected) === "unknown" && <> · <code>{selected.backend.mapping_status || "—"}</code></>}</dd></div>
              </dl>
              {selected.programming_qualification ? (
                <>
                  <dl>
                    <div>
                      <dt>{zh ? "燒錄資格" : "Qualification"}</dt>
                      <dd><strong className={softwareQualificationClass(selected.programming_qualification.state)}>{softwareQualificationLabel(selected.programming_qualification.state, zh)}</strong>{selected.programming_qualification.reviewed ? (zh ? " · exact ICPN 已審查" : " · exact ICPN reviewed") : (zh ? " · exact ICPN 尚未完成 Programming Qualification" : " · exact ICPN not yet programming-qualified")}</dd>
                    </div>
                    {selected.programming_qualification.provider && (
                      <>
                        <div><dt>{zh ? "Provider" : "Provider"}</dt><dd>{selected.programming_qualification.provider.provider_id} {selected.programming_qualification.provider.version}</dd></div>
                      </>
                    )}
                    {selected.programming_qualification.programming && (
                      <>
                        <div><dt>{zh ? "燒錄 VDD" : "Programming VDD"}</dt><dd>{voltageRange(selected.programming_qualification.programming.electrical.vdd_programming_v)}</dd></div>
                        {selected.programming_qualification.programming.electrical.external_vpp_required && (
                        <div><dt>External VPP</dt><dd>{selected.programming_qualification.programming.electrical.external_vpp_required ? (zh ? "需要" : "Required") : (zh ? "不需要" : "Not required")}</dd></div>
                        )}
                        <div><dt>{zh ? "介面" : "Transports"}</dt><dd>{selected.programming_qualification.programming.debug_transport.join(" · ")}</dd></div>
                      </>
                    )}
                  </dl>

                  {!selected.programming_qualification.reviewed && (
                    <div className="icSelectorProfileUnavailable">
                      {selected.backend.mapping_status === "mapped"
                        ? (zh
                          ? "OpenOCD CFG 已存在，但此 exact ICPN 的 Programming Qualification 仍為 UNKNOWN；CFG mapping 不能視為燒錄支援。"
                          : "An OpenOCD CFG mapping exists, but this exact ICPN remains UNKNOWN in Programming Qualification; mapping alone is not programming support.")
                        : (zh
                          ? "此 exact ICPN 尚未完成 Programming Qualification。"
                          : "This exact ICPN has not completed Programming Qualification.")}
                    </div>
                  )}
                </>
              ) : selected.selected_profile ? (
                <dl>
                  <div><dt>{zh ? "燒錄資格" : "Qualification"}</dt><dd>{zh ? "Qualification evidence 未隨此部署提供" : "Qualification evidence is unavailable in this deployment"}</dd></div>
                  <div><dt>{zh ? "燒錄 VDD" : "Programming VDD"}</dt><dd>{voltageRange(selected.selected_profile.programming.electrical.vdd_programming_v)}</dd></div>
                  {selected.selected_profile.programming.electrical.external_vpp?.required && (
                  <div><dt>External VPP</dt><dd>{selected.selected_profile.programming.electrical.external_vpp?.required ? (zh ? "需要" : "Required") : (zh ? "不需要" : "Not required")}</dd></div>
                  )}
                  <div><dt>{zh ? "介面" : "Transports"}</dt><dd>{Object.keys(selected.selected_profile.programming.interfaces).join(" · ") || "—"}</dd></div>
                </dl>
              ) : (
                <div className="icSelectorProfileUnavailable">
                  {zh ? "此部署未提供 Programming Qualification evidence；不能從 CFG mapping 推論燒錄支援。" : "Programming Qualification evidence is unavailable in this deployment; programming support cannot be inferred from CFG mapping."}
                </div>
              )}
            </section>

            <section className="icSelectorProfileSection" data-profile-section="compatibility">
              <div className="icSelectorProfileHead">
                <span>03</span>
                <div>
                  <h3>{zh ? "PLASMA Compatibility" : "PLASMA Compatibility"}</h3>
                  <p>{zh ? "PPU Ready 可由直接 HIL 或經審查的 Family Ready 推導；Socket 必須獨立驗證" : "PPU Ready identifies direct HIL or reviewed family derivation; Socket needs separate evidence"}</p>
                </div>
              </div>
              <dl>
                <div><dt>PPU</dt><dd title={physicalValidationDetail(selected.physical_validation.ppu_status, zh)}>{physicalValidationLabel("PPU", selected.physical_validation.ppu_status, zh)}</dd></div>
                <div><dt>Socket</dt><dd title={physicalValidationDetail(selected.physical_validation.socket_status, zh)}>{physicalValidationLabel("Socket", selected.physical_validation.socket_status, zh)}</dd></div>
              </dl>
            </section>

            <details className="icSelectorEvidenceDetails" data-detail-group="programming-technical" key={"technical:" + selected.identifier}>
              <summary>{zh ? "燒錄技術細節" : "Programming Technical Details"}</summary>
              <dl>
                {selected.backend.target_config && selected.backend.target_config !== selected.programming_qualification?.provider?.target_config && (
                  <div><dt>Production Target CFG</dt><dd><code>{selected.backend.target_config}</code></dd></div>
                )}
                {selected.programming_qualification ? (
                  <>
                    {selected.programming_qualification.provider && (
                      <>
                        <div><dt>Target CFG</dt><dd><code>{selected.programming_qualification.provider.target_config}</code></dd></div>
                        <div><dt>Flash Driver</dt><dd><code>{selected.programming_qualification.provider.flash_driver}</code></dd></div>
                      </>
                    )}
                    {selected.programming_qualification.programming && (
                      <>
                        {!selected.programming_qualification.programming.electrical.external_vpp_required && (
                        <div><dt>External VPP</dt><dd>{selected.programming_qualification.programming.electrical.external_vpp_required ? (zh ? "需要" : "Required") : (zh ? "不需要" : "Not required")}</dd></div>
                        )}
                        {selected.flash_size !== formatFlashBytes(selected.programming_qualification.programming.flash_geometry.main_flash_size_bytes) && <div><dt>{zh ? "燒錄 Flash 容量" : "Programming Flash size"}</dt><dd>{formatFlashBytes(selected.programming_qualification.programming.flash_geometry.main_flash_size_bytes)}</dd></div>}
                        <div><dt>{zh ? "Erase 單位" : "Erase unit"}</dt><dd>{selected.programming_qualification.programming.flash_geometry.variants?.some(v => v.dbank !== undefined) ? selected.programming_qualification.programming.flash_geometry.variants.map(v => `${v.bank_mode}: ${v.erase_unit_bytes} bytes`).join(" / ") : `${selected.programming_qualification.programming.flash_geometry.erase_unit_bytes ?? "—"} bytes`}</dd></div>
                        <div><dt>{zh ? "Program 單位" : "Program unit"}</dt><dd>{selected.programming_qualification.programming.flash_geometry.program_unit} · {selected.programming_qualification.programming.flash_geometry.program_unit_bytes} bytes</dd></div>
                        <div><dt>{zh ? "Page Count" : "Page count"}</dt><dd>{selected.programming_qualification.programming.flash_geometry.variants?.some(v => v.dbank !== undefined) ? selected.programming_qualification.programming.flash_geometry.variants.map(v => `${v.bank_mode}: ${v.page_count}`).join(" / ") : selected.programming_qualification.programming.flash_geometry.page_count ?? "—"}</dd></div>
                      </>
                    )}
                    {Object.keys(selected.programming_qualification.operations).length > 0 && (
                      <div>
                        <dt>{zh ? "Qualified Operations" : "Qualified Operations"}</dt>
                        <dd>{Object.entries(selected.programming_qualification.operations).map(([name, op]) => `${name.toUpperCase()}=${op.state}`).join(" · ")}</dd>
                      </div>
                    )}

                    {selected.selected_profile && Object.entries(selected.selected_profile.programming.interfaces).map(([name, iface]) => (
                      <div key={name}>
                        <dt>{name} {zh ? "原廠細節" : "manufacturer detail"}</dt>
                        <dd>
                          <strong>{iface.clock_hz ? formatClock(iface.clock_hz, zh) : humanizeStatus(iface.status ?? null)}</strong>
                          {iface.required_signal_pins?.length ? (
                            <div>Pins: {iface.required_signal_pins.map(pin => `${pin.signal}(${pin.mcu_pin})`).join(", ")}</div>
                          ) : null}
                        </dd>
                      </div>
                    ))}
                    {selected.selected_profile && (
                      <div><dt>{zh ? "燒錄程序" : "Programming flow"}</dt><dd className="icSelectorProgramFlow">{selected.selected_profile.programming.program_model.normal_write_flow.join(" → ")}</dd></div>
                    )}
                  </>
                ) : selected.selected_profile ? (
                  <>
                    {!selected.selected_profile.programming.electrical.external_vpp?.required && (
                  <div><dt>External VPP</dt><dd>{selected.selected_profile.programming.electrical.external_vpp?.required ? (zh ? "需要" : "Required") : (zh ? "不需要" : "Not required")}</dd></div>
                    )}
                  {Object.entries(selected.selected_profile.programming.interfaces).map(([name, iface]) => (
                    <div key={name}>
                      <dt>{name}</dt>
                      <dd>
                        <strong>{iface.clock_hz ? formatClock(iface.clock_hz, zh) : humanizeStatus(iface.status ?? null)}</strong>
                        {iface.required_signal_pins?.length ? <div>Pins: {iface.required_signal_pins.map(pin => `${pin.signal}(${pin.mcu_pin})`).join(", ")}</div> : null}
                      </dd>
                    </div>
                  ))}
                  <div><dt>{zh ? "Erase 單位" : "Erase unit"}</dt><dd>{selected.selected_profile.programming.flash_geometry.erase_unit_bytes} bytes</dd></div>
                  <div><dt>{zh ? "Program 單位" : "Program unit"}</dt><dd>{selected.selected_profile.programming.flash_geometry.program_unit} · {selected.selected_profile.programming.flash_geometry.program_unit_bytes} bytes</dd></div>
                  <div><dt>{zh ? "燒錄程序" : "Programming flow"}</dt><dd className="icSelectorProgramFlow">{selected.selected_profile.programming.program_model.normal_write_flow.join(" → ")}</dd></div>
                  </>
                ) : (
                  <div><dt>{zh ? "技術細節" : "Technical details"}</dt><dd>{zh ? "未提供 Qualification 或 Profile" : "Qualification or profile unavailable"}</dd></div>
                )}
              </dl>
            </details>

            <details className="icSelectorEvidenceDetails" data-detail-group="advanced" key={"advanced:" + selected.identifier}>
              <summary>{zh ? "進階證據" : "Advanced Evidence"}</summary>
              <details className="icSelectorEvidenceDetails" data-evidence-group="device">
                <summary>{zh ? "原廠與 IC 詳細規格" : "Manufacturer and IC details"}</summary>
                <dl>
                <div><dt>Base Device</dt><dd>{selected.base_device ?? "—"}{selected.nxp_manufacturer_device_profile ? (zh ? "（單料號暫代，未驗證共用 Base）" : " (exact SKU placeholder; common base unverified)") : ""}</dd></div>
                <div>
                  <dt>I/O Supply</dt>
                  <dd>{selected.manufacturer_device_basic_profile?.io_supply_v
                    ? voltageRange(selected.manufacturer_device_basic_profile.io_supply_v)
                    : selected.nxp_manufacturer_device_profile
                      ? (zh ? "未有個別原廠證據" : "Not independently sourced")
                      : selected.microchip_ic_information
                        ? (zh ? "UNKNOWN（無獨立原廠證據）" : "UNKNOWN (no independent manufacturer evidence)")
                        : "—"}</dd>
                </div>
                <div>
                  <dt>VDDA</dt>
                  <dd>{selected.manufacturer_device_basic_profile?.vdda_v
                    ? voltageRange(selected.manufacturer_device_basic_profile.vdda_v)
                    : selected.nxp_manufacturer_device_profile
                      ? (zh ? "未有個別原廠證據" : "Not independently sourced")
                      : selected.microchip_ic_information
                        ? (zh ? "UNKNOWN（無獨立原廠證據）" : "UNKNOWN (no independent manufacturer evidence)")
                        : "—"}</dd>
                </div>
                {selected.microchip_ic_information && (
                  <>
                    <div><dt>Core Model</dt><dd>{selected.microchip_ic_information.core_model}</dd></div>
                    <div><dt>{zh ? "原廠身分證據" : "Manufacturer identity evidence"}</dt><dd>{selected.microchip_ic_information.identity_state} · {zh ? "資訊完整性" : "Information complete"}: {selected.microchip_ic_information.information_complete ? "YES" : "NO"}{selected.microchip_ic_information.source.pdf_revision ? ` · ${selected.microchip_ic_information.source.pdf_revision} p.${selected.microchip_ic_information.source.pdf_printed_pages?.join(" / ") ?? "—"}` : ""}</dd></div>
                    <div><dt>Catalog Level</dt><dd>{catalogLevelLabel(selected.catalog_level)}</dd></div>
                    <div><dt>Programming Qualification</dt><dd>{selected.programming_qualification?.state ?? selected.microchip_ic_information.programming_state} · {selected.catalog_level >= 2 ? (zh ? "已達 L2" : "Level 2 reached") : (zh ? "尚未取得 L2" : "Level 2 not reached")}</dd></div>
                    <div><dt>PLASMA Verification</dt><dd>{selected.catalog_level === 3 ? "L3 VERIFIED" : selected.microchip_ic_information.compatibility_state} · {selected.catalog_level === 3 ? (zh ? "已達 L3" : "Level 3 reached") : (zh ? "尚未取得 L3" : "Level 3 not reached")}</dd></div>
                  </>
                )}
                </dl>
              </details>
              <details className="icSelectorEvidenceDetails" data-evidence-group="qualification">
                <summary>{zh ? "Catalog 與資格來源" : "Catalog and qualification provenance"}</summary>
                <dl>
              {selected.programming_qualification?.programming && <div><dt>Programming Profile</dt><dd><code>{selected.programming_qualification.programming.programming_profile_id}</code></dd></div>}
              {selected.programming_qualification?.data_only_publication && (
                <div><dt>{zh ? "Catalog 來源" : "Catalog source"}</dt><dd>{selected.catalog_verification.source_authority ?? "—"} · {selected.catalog_verification.source_reference ?? "—"}</dd></div>
              )}
              {selected.manufacturer_device_basic_profile && (
                <>
                  <div><dt>Device Basic Profile</dt><dd>{selected.manufacturer_device_basic_profile.profile_id}</dd></div>
                  <div><dt>{zh ? "Device Basic 來源" : "Device Basic source"}</dt><dd>ST official · {selected.manufacturer_device_basic_profile.evidence?.observed_at_utc ?? (zh ? "產品目錄已發布" : "Published product Catalog")}</dd></div>
                </>
              )}
              <div><dt>Mapping</dt><dd>{humanizeStatus(selected.backend.mapping_method)}</dd></div>
              {selected.programming_qualification && (
                <>
                  {selected.programming_qualification.registry_id && (
                    <div><dt>{zh ? "軟體資格 Registry 版本（非 IC 封裝）" : "Software qualification registry revision (not IC package)"}</dt><dd><code>{selected.programming_qualification.registry_id}</code><div>{zh ? "累積資格登錄識別；可能以最近新增的資格批次命名，不代表本 IC 的封裝或單獨驗證批次。" : "Registry identity may be named after its latest increment; it does not identify this IC’s package or individual qualification packet."}</div></dd></div>
                  )}
                  {selected.programming_qualification.provider && (
                    <>
                      <div><dt>{zh ? "Qualified Provider Commit" : "Qualified provider commit"}</dt><dd><code>{selected.programming_qualification.provider.source_commit}</code></dd></div>
                      <div><dt>{zh ? "Qualified Runtime ID" : "Qualified runtime ID"}</dt><dd><code>{selected.programming_qualification.provider.runtime_id}</code></dd></div>
                    </>
                  )}
                </>
              )}
              <div><dt>Product Catalog Revision</dt><dd><code>{selected.catalog.active_revision_sha256 ? shortRevision(selected.catalog.active_revision_sha256) : (zh ? "未提供" : "Not provided")}</code></dd></div>
              <div><dt>Source Catalog Revision</dt><dd><code>{shortRevision(selected.catalog.revision_sha256)}</code></dd></div>
              <div><dt>Authority</dt><dd>{selected.catalog_verification.source_authority ?? "—"}</dd></div>
              <div><dt>ICPN Evidence</dt><dd>{manufacturerPartLabel(selected.catalog_verification.status, zh)} · {humanizeStatus(selected.catalog_verification.status)}</dd></div>
              {selected.selected_profile && (
                <>
                  <div><dt>{zh ? "Manufacturer Baseline" : "Manufacturer baseline"}</dt><dd><code>{selected.selected_profile.manufacturer_baseline.baseline_id}</code></dd></div>
                  <div><dt>Baseline SHA-256</dt><dd><code>{selected.selected_profile.manufacturer_baseline.sha256}</code></dd></div>
                </>
              )}
                </dl>
              </details>
              <details className="icSelectorEvidenceDetails" data-evidence-group="physical">
                <summary>{zh ? "實機與 Family Ready 驗證紀錄" : "Physical and Family Ready evidence"}</summary>
                <dl>
                <div><dt>PPU</dt><dd>{physicalValidationDetail(selected.physical_validation.ppu_status, zh)}{selected.programming_qualification?.verified_configurations.filter(config => config.verification_type === "PPU_SITE").map(config => <div key={config.configuration_id}>{config.ppu_site.model} · Site {config.ppu_site.site_id}</div>)}</dd></div>
                <div><dt>Socket</dt><dd>{physicalValidationDetail(selected.physical_validation.socket_status, zh)}</dd></div>
              {selected.programming_qualification?.family_ready && (
                <div><dt>PPU Ready · Family Ready</dt><dd>
                  {selected.programming_qualification.family_ready.group_id}
                  {selected.programming_qualification.family_ready.manufacturer_guide && <>{" · "}<a href={selected.programming_qualification.family_ready.manufacturer_guide.uri} target="_blank" rel="noopener noreferrer">{selected.programming_qualification.family_ready.manufacturer_guide.document}</a></>}
                  {` · OpenOCD ${selected.programming_qualification.family_ready.provider.target_config}`}
                  {` · ${selected.programming_qualification.family_ready.erase_unit_bytes} bytes/page`}
                  {` · ${zh ? "直接 HIL 參考配置" : "Direct HIL anchor"}: ${selected.programming_qualification.family_ready.anchor_configuration_id}`}
                  {` · ${zh ? "此 exact ICPN 未實機驗證" : "This exact ICPN was not physically tested"}`}
                </dd></div>
              )}
              {selected.programming_qualification?.verified_configurations.map(configuration => (
                <div key={configuration.configuration_id}>
                  <dt>{configuration.verification_type === "PPU_SITE" ? "PPU Ready" : "Socket Ready"}</dt>
                  <dd>
                    {configuration.configuration_id} · {configuration.ppu_site.model} Site {configuration.ppu_site.site_id}
                    {` · ${configuration.physical_scope.join(" / ")} · HIL ${configuration.result}`}
                    {configuration.electrical_measurement && ` · ${zh ? "電氣量測" : "Electrical measurement"}: ${configuration.electrical_measurement}`}
                    {configuration.limitations.length > 0 && ` · ${zh ? "限制" : "Limits"}: ${configuration.limitations.join("; ")}`}
                  </dd>
                </div>
              ))}
                </dl>
              </details>
              <details className="icSelectorEvidenceDetails" data-evidence-group="research">
                <summary>{zh ? "上游及候選 Backend 研究證據" : "Upstream and candidate backend research evidence"}</summary>
              <dl>
                <div><dt>{zh ? "Upstream OpenOCD CFG（來源證據）" : "Upstream OpenOCD CFG (source evidence)"}</dt><dd>{selected.upstream_openocd_evidence ? <code>{selected.upstream_openocd_evidence.target_cfg.path}</code> : (zh ? "未獨立核對（不代表不存在）" : "Not independently attested (not evidence of absence)")}</dd></div>
                <div><dt>{zh ? "Upstream Flash Driver（來源證據）" : "Upstream Flash Driver (source evidence)"}</dt><dd>{selected.upstream_openocd_evidence?.flash_driver ? <code>{selected.upstream_openocd_evidence.flash_driver.path}</code> : (zh ? "無此料號的 Flash Driver 證據" : "No part-specific Flash driver evidence")}</dd></div>
                <div><dt>{zh ? "Upstream Device ID／DEVID" : "Upstream Device ID / DEVID"}</dt><dd>{selected.upstream_openocd_evidence?.device_id ? <code>{selected.upstream_openocd_evidence.device_id.value}</code> : (zh ? "無獨立 DEVID 證據" : "No independent DEVID evidence")}</dd></div>
                {selected.upstream_openocd_evidence && (
                  <>
                    <div><dt>{zh ? "來源版本／Commit" : "Source version / commit"}</dt><dd>{selected.upstream_openocd_evidence.source_version} · <code>{shortRevision(selected.upstream_openocd_evidence.source_commit)}</code></dd></div>
                    <div><dt>{zh ? "證據／權限界線" : "Evidence / authority boundary"}</dt><dd>{zh ? "僅上游原始碼；不代表已安裝、已綁定、可執行燒錄或實機通過" : "Upstream source only; no installed runtime, Production binding, programming execution or physical qualification"}</dd></div>
                  </>
                )}
              </dl>

                <dl>
              {!selected.backend_providers?.length && selected.backend_source_reference && (
                <>
                  <div><dt>{zh ? "Backend Provider" : "Backend provider"}</dt><dd>{selected.backend_source_reference.provider_name} ({selected.backend_source_reference.provider_id})</dd></div>
                  <div><dt>{zh ? "來源版本" : "Source version"}</dt><dd>{selected.backend_source_reference.source_version ?? (zh ? "未確認" : "Not attested")}</dd></div>
                  <div><dt>{zh ? "來源 Commit" : "Source commit"}</dt><dd><code>{selected.backend_source_reference.source_commit ?? (zh ? "未確認" : "Not attested")}</code></dd></div>
                  <div><dt>{zh ? "來源儲存庫" : "Source repository"}</dt><dd><code>{selected.backend_source_reference.source_repository ?? "—"}</code></dd></div>
                  <div><dt>{zh ? "發行 Runtime ID" : "Pinned release runtime ID"}</dt><dd><code>{selected.backend_source_reference.pinned_release_runtime_id ?? (zh ? "未確認" : "Not attested")}</code></dd></div>
                  <div><dt>{zh ? "已安裝 Runtime ID" : "Installed runtime ID"}</dt><dd>{selected.backend_source_reference.installed_runtime_id ?? (zh ? "未提供實機證據" : "No device attestation")}</dd></div>
                  <div><dt>Binary SHA-256</dt><dd><code>{selected.backend_source_reference.installed_binary_sha256 ?? (zh ? "未提供實機證據" : "No device attestation")}</code></dd></div>
                  <div><dt>{zh ? "驗證範圍" : "Evidence scope"}</dt><dd>{selected.backend_source_reference.evidence_scope === "catalog_mapping_only"
                    ? (zh ? "僅 Catalog 路由證據" : "Catalog route evidence only")
                    : (zh ? "僅固定來源研究證據" : "Pinned source research only")}</dd></div>
                </>
              )}

              {selected.backend_providers?.map((provider, idx) => (
                <div key={provider.provider_id} className="icSelectorBackendProvider">
                  <dt>{zh ? "Backend 選項" : "Backend option"} {idx + 1}</dt>
                  <dd>
                    <strong>{provider.provider_id} · {provider.mapping_status === "candidate" ? "Candidate" : "Mapped"}</strong>
                    <div>{zh ? "來源 Distribution" : "Source distribution"}: {provider.provider_distribution}</div>
                    <div>{zh ? "來源版本" : "Source version"}: {provider.source_version ?? (zh ? "未確認" : "Unknown")}</div>
                    <div>Source Repository: <code>{provider.source_repository}</code></div>
                    <div>Source Commit: <code>{provider.source_commit}</code></div>
                    <div>Runtime ID: <code>{provider.declared_release_runtime_id ?? (zh ? "未建立正式發行綁定" : "No declared release binding")}</code></div>
                    <div>Flash Driver: <code>{provider.flash_driver ?? (zh ? "未個別驗證" : "Not individually proven")}</code></div>
                    <div>Target CFG: <code>{provider.target_config}</code></div>
                    <div>{zh ? "已安裝 Runtime" : "Installed runtime"}: {provider.installed_runtime_id ?? (zh ? "尚無實機安裝證據" : "Not attested")}</div>
                    <div>Installed Binary SHA-256: <code>{provider.installed_binary_sha256 ?? (zh ? "尚無實機安裝證據" : "Not attested")}</code></div>
                    <div>{zh ? "Provider 層級離線建置證據（非逐顆 MCU 驗證）" : "Provider-level offline build evidence (not per-IC qualification)"}: {provider.software_build_evidence.length === 0
                      ? (zh ? "無此版本的獨立建置驗證紀錄" : "No independent build evidence for this variant")
                      : provider.software_build_evidence.map(build => (
                        <div key={build.architecture} className="icSelectorBackendBuild">
                          <a href={`https://github.com/physicslu/plasma/actions/runs/${build.github_actions_run_id}`} target="_blank" rel="noreferrer">
                            {build.architecture} · {build.qualification}
                          </a>
                          <div>Build Runtime ID: <code>{build.runtime_id}</code></div>
                          <div>Artifact SHA-256: <code>{build.artifact_sha256}</code></div>
                          <div>Payload SHA-256: <code>{build.payload_sha256}</code></div>
                          <div>{zh ? "驗證界線" : "Evidence scope"}: {build.scope} · {zh ? "未實機測試" : "No physical test"}</div>
                        </div>
                      ))}
                    </div>
                    <div>{zh ? "執行權限" : "Execution"}: {zh ? "未開放（僅 Metadata）" : "Not enabled (metadata only)"}</div>
                  </dd>
                </div>
              ))}
              {selected.backend_candidate && (
                <>
                  <div><dt>{zh ? "候選引擎" : "Candidate engine"}</dt><dd>{selected.backend_candidate.flash_driver} · {zh ? "僅研究" : "research only"}</dd></div>
                  <div><dt>{zh ? "預期晶片 ID" : "Expected device ID"}</dt><dd><code>{selected.backend_candidate.expected_device_id}</code> ({zh ? "原始碼推定，未實測" : "source inferred, not measured"})</dd></div>
                  <div><dt>{zh ? "候選設定檔" : "Candidate config"}</dt><dd><code>{selected.backend_candidate.target_config_source_path}</code> ({zh ? "未安裝" : "not installed"})</dd></div>
                  <div><dt>{zh ? "來源 Commit" : "Source commit"}</dt><dd><code>{shortRevision(selected.backend_candidate.source_commit)}</code></dd></div>
                  {selected.backend_candidate.loader_source_path && (
                    <div><dt>{zh ? "候選 Flash Loader" : "Candidate Flash loader"}</dt><dd><code>{selected.backend_candidate.loader_source_path}</code> ({zh ? "未安裝／未驗證" : "not installed/verified"})</dd></div>
                  )}
                  {selected.backend_candidate.dfp_exact_variant_status && (
                    <div><dt>{zh ? "DFP 精確料號" : "DFP exact variant"}</dt><dd>{selected.backend_candidate.dfp_exact_variant_status === "exact" ? (zh ? "符合舊版 DFP" : "matched in pinned DFP") : (zh ? "僅 Base Device，待補強適用性" : "base device only; applicability pending")}</dd></div>
                  )}
                </>
              )}

                </dl>
              </details>
            </details>

            {selected.backend_candidate && (
              <div className="icSelectorCandidateBoundary" role="note">
                <strong>{zh ? "Backend Candidate Registry · 尚不可燒錄" : "Backend Candidate Registry · Not programmable"}</strong>
                <p>{zh
                  ? "僅有固定來源版本的研究證據；預期 Device ID 尚未從實體 IC 讀取，FPGA SWD、電氣條件及 Flash 操作都尚未驗證。候選資訊不會修改 Production Mapping。"
                  : "Source-pinned research only. Silicon ID, FPGA SWD, electrical limits and Flash operations have not been verified. This candidate does not modify Production Mapping."}</p>
              </div>
            )}
            <div className="icSelectorBoundary">
              {selected.catalog_level === 3
                ? (zh
                  ? "L3 PLASMA Verified：PPU Ready 可來自該料號直接實機 HIL 或 Family Ready 共用演算法資格推導（後者不代表該料號已實機 PASS）；Socket Ready 必須獨立實測。實際 Job 仍需符合 Site、Runtime、電氣與安全條件。"
                  : "L3 PLASMA Verified: PPU Ready may be direct HIL or reviewed Family Ready inference (not a physical PASS for this exact ICPN). Socket Ready requires its own HIL. Current Site, Runtime, electrical and safety gates still apply.")
                : selected.catalog_level === 1
                ? (zh
                  ? "L1 Programming Candidate：已有具體、可追溯的 programming route，但尚未完成 qualification。這類 IC 可作為客戶委託 Programming Qualification 的候選，不能直接建立燒錄 Job。"
                  : "L1 Programming Candidate: a concrete source-backed programming route exists, but qualification is incomplete. It may be a support-request candidate and cannot directly create a programming job.")
                : selected.programming_qualification?.state === "SUPPORTED"
                ? (zh
                  ? "L2 Programmable：此 exact ICPN 已完成軟體 Programming Qualification，可作為客戶委託 PLASMA hardware/HIL validation 的候選；尚未等同 L3 PLASMA Verified。"
                  : "L2 Programmable: software Programming Qualification is complete. It may be a candidate for PLASMA hardware/HIL validation, but it is not yet equivalent to L3 PLASMA Verified.")
                : selected.programming_qualification?.state === "UNKNOWN" && selected.backend.mapping_status === "mapped"
                  ? (zh
                    ? "OpenOCD CFG mapping 已存在，但此 exact ICPN 的 Programming Qualification 仍為 UNKNOWN；不能把 CFG exists 解讀成已支援燒錄。"
                    : "An OpenOCD CFG mapping exists, but this exact ICPN remains UNKNOWN in Programming Qualification; CFG existence is not programming support.")
                  : selected.backend_candidate
                ? (zh
                  ? "這顆 IC 已收錄於 Production Catalog，但目前沒有可執行的 OpenOCD Backend，無法視為已支援燒錄。"
                  : "This IC is in the Production Catalog, but no executable OpenOCD backend is mapped. It is not programming-qualified.")
                : (selected.backend.mapping_status === "mapped"
                  ? (zh
                    ? "原廠料號已確認且 OpenOCD 設定已存在，但這兩項都不代表 PPU 或 Socket 已完成實機測試。實機驗證必須另外建立對應的 PPU / Socket 測試證據。"
                    : "The manufacturer part is confirmed and an OpenOCD configuration exists, but neither proves PPU or Socket hardware validation. PPU/Socket test evidence remains separate.")
                  : (zh
                    ? "這顆原廠料號已收錄，但尚無正式 OpenOCD Mapping 或足夠實機證據。"
                    : "This manufacturer part is cataloged without a Production OpenOCD mapping or physical qualification."))}
            </div>
          </>
        ) : (
          <div className="icSelectorDetailEmpty">
            <b>{zh ? "尚未選擇 ICPN" : "No ICPN selected"}</b>
            <p>{zh ? "從 L1–L3 IC Selector 搜尋結果選擇一筆查看資格與驗證證據。" : "Choose an L1–L3 IC Selector result to inspect qualification and validation evidence."}</p>
          </div>
        )}
      </aside>
    </section>
  );
}
