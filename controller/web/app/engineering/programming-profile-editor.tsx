"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useI18n } from "../i18n";
import {
  COMPLETION_POLICIES,
  createProgrammingProfile,
  deleteProgrammingProfile,
  listFpgaImages,
  listProgrammingProfiles,
  MAX_RETRY_LIMIT,
  SEQUENCE_OPERATIONS,
  saveProgrammingProfile,
  type CompletionPolicy,
  type ConfigJob,
  type CustomerRoute,
  type EffectiveProgramming,
  type FlashWaits,
  type FpgaImageView,
  type ProfileDocument,
  type ProgrammingProfileReference,
  type ProgrammingProfileView,
  type WaitRule,
} from "./bundle-programming-api";
import { BootstrapApiError } from "./ppu-bootstrap-api";
import "./programming-profile-editor.css";

// Programming Profile v2 Phase 3. EMode creates, edits, duplicates, saves and
// deletes Controller-local Profiles; PMode only selects and views one. The
// Manager validates and stores every Profile (SQLite Catalog database). A
// Batch runs only a SAVED revision: unsaved editor values never reach a Job.
// #2052: to the user this is a Config, everything a Job needs but the Programming Image.
// Choosing one chooses its Route too; there is no second menu for Routes.

/** The Profile a Batch will run: a built-in Route Profile or a saved revision. */
export type ProfileSelection = { kind: "builtin"; routeId: string } | { kind: "user"; profileId: string };

export type SelectedProfile = {
  view: ProgrammingProfileView;
  /** What the Batch request names; null for a built-in Profile. */
  reference: ProgrammingProfileReference | null;
  /** The Flash window a Job of this Profile may address. */
  region: { address: number; size: number };
};

const SECTIONS = ["general", "operations", "memory", "provider", "completion", "job", "electrical"] as const;
type Section = typeof SECTIONS[number];
const SECTION_LABELS: Record<Section, [string, string]> = {
  general: ["一般 / IC 身分", "General / IC Identity"],
  operations: ["燒錄操作", "Programming Operations"],
  memory: ["Memory Regions", "Memory Regions"],
  provider: ["Provider 設定", "Provider Settings"],
  completion: ["完成策略", "Completion Policy"],
  job: ["Job 設定", "Job Settings"],
  electrical: ["電氣 / 硬體能力", "Electrical / Hardware"],
};
const OPERATION_ORDER = ["erase", "program", "verify", "read"];
const NO_VIEWS: ProgrammingProfileView[] = [];

type Draft = { profileId: string | null; revision: number | null; displayName: string;
  baseRouteId: string; document: ProfileDocument; job: ConfigJob };

function hex(value: number): string {
  return `0x${value.toString(16).toUpperCase().padStart(8, "0")}`;
}

function parseNumber(raw: string): number | null {
  const text = raw.trim();
  const value = /^0x[0-9a-f]+$/i.test(text) ? Number.parseInt(text.slice(2), 16)
    : /^\d+$/.test(text) ? Number.parseInt(text, 10) : Number.NaN;
  return Number.isSafeInteger(value) ? value : null;
}

/** The read workflow exists exactly when the Region permits read. */
function withWorkflows(document: ProfileDocument): ProfileDocument {
  const operations = document.memory.regions[0]?.operations ?? [];
  const workflows: ProfileDocument["workflows"] = { programming: document.workflows.programming };
  if (operations.includes("read")) {
    workflows.read = document.workflows.read ?? { steps: [{ id: "read", type: "provider.execute", procedure: "read" }] };
  }
  return { ...document, workflows };
}

export function errorText(reason: unknown): string {
  if (reason instanceof BootstrapApiError) return `${reason.code ?? reason.status}: ${reason.message}`;
  return reason instanceof Error ? reason.message : String(reason);
}

export function selectedProfileOf(views: ProgrammingProfileView[], selection: ProfileSelection | null): SelectedProfile | null {
  if (!selection) return null;
  const view = views.find(item => selection.kind === "builtin"
    ? item.kind === "builtin" && item.base_route_id === selection.routeId
    : item.kind === "user" && item.profile_id === selection.profileId);
  if (!view || view.status !== "VALID") return null;
  const region = view.profile.memory.regions[0];
  return {
    view,
    reference: view.kind === "user" && view.profile_id && view.revision != null
      ? { profile_id: view.profile_id, revision: view.revision, snapshot_sha256: view.snapshot_sha256 } : null,
    region: { address: region.address, size: region.size },
  };
}



const RISK_TEXT: Record<string, [string, string]> = {
  BUSY_CHECK_OFF: ["BSY Check 關閉：依時間等待，不逐筆確認寫入完成；建議執行 Verify",
    "BSY check off: waits by time and does not confirm that each write is done; Verify is recommended"],
  BUSY_CHECK_OFF_NO_VERIFY: ["BSY Check 關閉且未選 Verify：如果有寫入未完成，仍會顯示 PASS",
    "BSY check off and no Verify: a write that was not completed would still show PASS"],
  PACING_BELOW_MANUFACTURER_PROGRAM_TIME: ["BSY Check 關閉，且 Pacing 低於原廠最長燒錄時間：可能漏寫；只有 Verify 能發現",
    "BSY check off and the pacing is shorter than the manufacturer's longest program time: writes can be lost; only Verify finds that"],
  PROGRAM_TIMEOUT_BELOW_MANUFACTURER_TIME: ["Program Unit Timeout 低於原廠最長燒錄時間：正常的 IC 也可能被判為 FAIL",
    "The Program Unit Timeout is shorter than the manufacturer's longest program time: a good IC can end as FAIL"],
  ERASE_TIMEOUT_BELOW_MANUFACTURER_TIME: ["Erase Unit Timeout 低於原廠最長抹除時間：正常的 IC 也可能被判為 FAIL",
    "The Erase Unit Timeout is shorter than the manufacturer's longest erase time: a good IC can end as FAIL"],
};

const WAIT_FIELDS = [
  ["program_unit_timeout_ms", "program_unit_timeout_ms", "Program Unit Timeout", "ms"],
  ["erase_unit_timeout_ms", "erase_unit_timeout_ms", "Erase Unit Timeout", "ms"],
  ["busy_polling_interval_us", "busy_poll_us", "Busy Polling Interval", "µs"],
] as const;

/** One text for the check that is off: the pacing decides which one applies. */
function shownRisks(risks: string[]): string[] {
  return risks.includes("PACING_BELOW_MANUFACTURER_PROGRAM_TIME")
    ? risks.filter(risk => risk !== "BUSY_CHECK_OFF") : risks;
}

/** The time limits for one Flash unit, as the Programmer applies them. */
export function flashWaitsText(waits: FlashWaits): string {
  return `Program ≤ ${waits.program_unit_timeout_ms} ms · Erase ≤ ${waits.erase_unit_timeout_ms} ms · Poll ${waits.busy_poll_us} µs`;
}

function programmingText(effective: EffectiveProgramming): string {
  return `Pacing ${effective.pacing_us} µs · BSY ${effective.busy_check ? "ON" : "OFF"}`;
}

/** The saved programming settings and their risks, for the START confirmation. */
export function programmingRows({ effective }: { effective: EffectiveProgramming | null },
  operations: readonly string[] | null, locale: string): [string, string][] {
  if (!effective || !operations?.some(item => item === "program" || item === "erase")) return [];
  const program = operations.includes("program");
  const risks = shownRisks(effective.risks).filter(risk => risk.startsWith("ERASE_") ? operations.includes("erase") : program);
  const unproven = program && !effective.busy_check && !operations.includes("verify");
  const zh = locale === "zh-TW";
  return [...(program ? [["Flash write", programmingText(effective)] as [string, string]] : []),
    ["Flash waits", flashWaitsText(effective)],
    ...[...risks, ...(unproven ? ["BUSY_CHECK_OFF_NO_VERIFY"] : [])].map((risk): [string, string] => [zh ? "風險" : "Risk", RISK_TEXT[risk]?.[zh ? 0 : 1] ?? risk])];
}

/** Unsaved editor values as a Job would run them; the Manager judges them again on Save. */
function draftProgramming(settings: ProfileDocument["provider"]["settings"], longest: number | null,
  rules: Partial<Record<keyof ProfileDocument["provider"]["settings"], unknown>> = {}): EffectiveProgramming {
  const wait = (name: (typeof WAIT_FIELDS)[number][0]) => settings[name] ?? (rules[name] as WaitRule | undefined)?.default ?? 0;
  const short = (name: "program_unit_timeout_ms" | "erase_unit_timeout_ms") =>
    wait(name) < ((rules[name] as WaitRule | undefined)?.manufacturer_reference?.longest_ms ?? 0);
  const pacing = settings.programming_pacing_us ?? 0;
  const check = (settings.busy_check_enable ?? true) || pacing === 0;
  return { pacing_us: pacing, busy_check: check, program_unit_timeout_ms: wait("program_unit_timeout_ms"),
    erase_unit_timeout_ms: wait("erase_unit_timeout_ms"), busy_poll_us: wait("busy_polling_interval_us"),
    risks: [...(check ? [] : ["BUSY_CHECK_OFF",
      ...(longest != null && pacing < longest ? ["PACING_BELOW_MANUFACTURER_PROGRAM_TIME"] : [])]),
    ...(short("program_unit_timeout_ms") ? ["PROGRAM_TIMEOUT_BELOW_MANUFACTURER_TIME"] : []),
    ...(short("erase_unit_timeout_ms") ? ["ERASE_TIMEOUT_BELOW_MANUFACTURER_TIME"] : [])] };
}

export function ProgrammingProfileSelector({
  mode, alias, icpn, customerRoutes, disabled, selection, onSelect, finalization, onFinalization, onProfiles,
}: {
  mode: "engineering" | "production";
  alias: string | null;
  icpn: string | null;
  /** Only to name the damaged ones; a valid one has its own built-in Config. */
  customerRoutes: CustomerRoute[];
  disabled: boolean;
  selection: ProfileSelection | null;
  onSelect: (selection: ProfileSelection | null) => void;
  /** This Job's Completion Policy; null: the Config decides it. */
  finalization: CompletionPolicy | null;
  onFinalization: (policy: CompletionPolicy) => void;
  /** Every Profile view of this IC, so the workspace can resolve the selection. */
  onProfiles: (views: ProgrammingProfileView[]) => void;
}) {
  const { locale } = useI18n();
  const L = (zh: string, en: string) => (locale === "zh-TW" ? zh : en);
  const [views, setViews] = useState<ProgrammingProfileView[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const editable = mode === "engineering";

  // The Manager's Profile list of this IC (a pure read; no state is set here).
  const loadViews = useCallback(async (): Promise<{ views: ProgrammingProfileView[]; error: string | null }> => {
    if (!icpn) return { views: NO_VIEWS, error: null };
    try {
      const listed = await listProgrammingProfiles(alias, icpn);
      return { views: [...listed.builtin, ...listed.profiles], error: null };
    } catch (reason) {
      return { views: NO_VIEWS, error: errorText(reason) };
    }
  }, [alias, icpn]);
  const apply = useCallback((result: { views: ProgrammingProfileView[]; error: string | null }) => {
    setViews(result.views);
    onProfiles(result.views);
    setError(result.error);
    return result.views;
  }, [onProfiles]);
  const reload = useCallback(async () => apply(await loadViews()), [apply, loadViews]);

  useEffect(() => {
    let cancelled = false;
    void loadViews().then(result => {
      if (cancelled) return;
      const next = apply(result);
      // Only when nothing is chosen. A choice that is gone stays, and blocks the START.
      if (!selection) onSelect(defaultSelection(next));
    });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [alias, icpn, selection === null]);

  // A Config list belongs to its IC: nothing is shown before one is chosen.
  const shown = icpn ? views : NO_VIEWS;
  const selected = selectedProfileOf(shown, selection);
  const permittedKey = (selected?.view.profile.completion.permitted ?? ["NO_RESET"]).join(",");
  const permitted = permittedKey.split(",") as CompletionPolicy[];
  useEffect(() => {
    if (finalization && !permittedKey.split(",").includes(finalization)) onFinalization("NO_RESET");
  }, [permittedKey, finalization, onFinalization]);

  const value = selection ? (selection.kind === "builtin" ? `builtin:${selection.routeId}` : `user:${selection.profileId}`) : "";

  function choose(raw: string) {
    if (!raw) return onSelect(null);
    const [kind, id] = [raw.slice(0, raw.indexOf(":")), raw.slice(raw.indexOf(":") + 1)];
    onSelect(kind === "builtin" ? { kind: "builtin", routeId: id } : { kind: "user", profileId: id });
    onFinalization("NO_RESET");
  }

  function openEditor(kind: "new" | "edit" | "duplicate") {
    const source = selected?.view ?? shown.find(item => item.kind === "builtin");
    if (!source) return;
    setDraft({
      profileId: kind === "edit" ? source.profile_id : null,
      revision: kind === "edit" ? source.revision : null,
      displayName: kind === "edit" ? source.display_name
        : kind === "duplicate" ? `${source.display_name} (copy)`.slice(0, 96)
        : `${source.exact_icpn} profile`,
      baseRouteId: source.base_route_id,
      document: JSON.parse(JSON.stringify(source.profile)) as ProfileDocument,
      job: source.job ?? { fpga_package_sha256: null, target_finalization: "NO_RESET", retry_limit: 0,
        operations: SEQUENCE_OPERATIONS.filter(item => source.profile.memory.regions[0].operations.includes(item)) },
    });
    setDirty(kind !== "edit");
    setNotice(null);
  }

  async function save() {
    if (!alias || !draft) return;
    setSaving(true);
    setNotice(null);
    try {
      const document = withWorkflows(draft.document);
      const saved = draft.profileId && draft.revision != null
        ? await saveProgrammingProfile(alias, draft.profileId, {
          revision: draft.revision, display_name: draft.displayName, base_route_id: draft.baseRouteId, profile: document, job: draft.job })
        : await createProgrammingProfile(alias, {
          display_name: draft.displayName, base_route_id: draft.baseRouteId, profile: document, job: draft.job });
      await reload();
      onSelect({ kind: "user", profileId: saved.profile_id! });
      setDraft({ ...draft, profileId: saved.profile_id, revision: saved.revision, document: saved.profile });
      setDirty(false);
      setNotice(L(`已儲存 revision ${saved.revision} · SHA256 ${saved.snapshot_sha256.slice(0, 12)}`,
        `Saved revision ${saved.revision} · SHA256 ${saved.snapshot_sha256.slice(0, 12)}`));
    } catch (reason) {
      const conflict = reason instanceof BootstrapApiError && reason.code === "profile_revision_conflict";
      setNotice(conflict
        ? L("Revision 衝突：此 Config 已被其他 Client 修改；未覆蓋任何內容，請重新載入。",
          "Revision conflict: another client changed this Config; nothing was overwritten. Reload it.")
        : L(`Manager 拒絕儲存：${errorText(reason)}`, `The Manager refused to save: ${errorText(reason)}`));
    } finally {
      setSaving(false);
    }
  }

  async function remove() {
    const view = selected?.view;
    if (!alias || !view || view.kind !== "user" || view.revision == null) return;
    try {
      await deleteProgrammingProfile(alias, view.profile_id!, view.revision);
      setDraft(null);
      setDirty(false);
      onSelect(defaultSelection(await reload()));
      setNotice(L("已刪除；歷史 revision 仍保留供 Receipt / Recovery 追溯。",
        "Deleted; its revisions stay readable for Receipts and Recovery."));
    } catch (reason) {
      setNotice(errorText(reason));
    }
  }

  const summary = selected ? profileSummary(selected.view, L) : null;
  // A Profile belongs to one exact IC: nothing is shown before one is chosen.
  if (!icpn) return null;
  return (
    <div className="programmingProfileSelector" data-programming-profile={mode}>
      <div className="programmingProfileRow">
        <label>
          <span>Config</span>
          <select aria-label={`${mode === "engineering" ? "Engineering" : "Production"} Config`}
            value={value} disabled={disabled || !shown.length} onChange={event => choose(event.target.value)}>
            {!selection && <option value="">{shown.length ? L("請選擇 Config", "Select a Config") : L("無可用 Config", "No Config")}</option>}
            {selection && !shown.some(item => value === viewValue(item)) && <option value={value} disabled>{L("已不存在", "Not available")} · {value.slice(value.indexOf(":") + 1)}</option>}
            {shown.filter(item => item.kind === "builtin").map(item => (
              <option key={`b-${item.base_route_id}`} value={viewValue(item)}>{builtinLabel(item, L)}</option>
            ))}
            {customerRoutes.flatMap(item => item.status === "INVALID"
              ? [<option key={item.route_id} value={`invalid:${item.route_id}`} disabled>{item.route_id} · INVALID ({item.reason})</option>] : [])}
            {shown.filter(item => item.kind === "user").map(item => (
              <option key={item.profile_id} value={`user:${item.profile_id}`} disabled={item.status !== "VALID"}>
                {item.display_name} · r{item.revision}{item.status !== "VALID" ? ` · INVALID (${item.errors.join(", ")})` : ""}
              </option>
            ))}
          </select>
        </label>
        {finalization && <label>
          <span>{L("完成策略（本次 Job）", "Completion (this Job)")}</span>
          <select aria-label="Job Completion Policy" value={finalization} disabled={disabled || !selected}
            onChange={event => onFinalization(event.target.value as CompletionPolicy)}>
            {COMPLETION_POLICIES.map(policy => (
              <option key={policy} value={policy} disabled={!permitted.includes(policy)}>{policy}</option>
            ))}
          </select>
        </label>}
        {selected?.view.base_route_id.startsWith("customer.") && <small className="programmingProfileDirty" data-customer-route>
          CUSTOMER / NOT QUALIFIED</small>}
        {editable && (
          <div className="programmingProfileActions">
            <button type="button" disabled={disabled || !shown.length} onClick={() => openEditor("new")}>{L("新增", "New")}</button>
            <button type="button" disabled={disabled || selected?.view.kind !== "user"} onClick={() => openEditor("edit")}>{L("編輯", "Edit")}</button>
            <button type="button" disabled={disabled || !selected} onClick={() => openEditor("duplicate")}>{L("複製", "Duplicate")}</button>
            <button type="button" disabled={disabled || selected?.view.kind !== "user"} onClick={() => void remove()}>{L("刪除", "Delete")}</button>
          </div>
        )}
        {summary && <small className="programmingProfileSummary" data-programming-profile-summary title={summary}>{summary}</small>}
      </div>
      {editable && selected && !selected.view.job && <small className="programmingProfileNotice" data-config-incomplete>{L(
        "此 Config 沒有 Job 設定，只能用於單次燒錄；要建立 Project，請先編輯並儲存 Job 設定。",
        "This Config has no Job settings, so it is only for single Batches. Edit and save its Job Settings to use it in a Project.")}</small>}
      {shownRisks(selected?.view.effective_programming?.risks ?? []).map(risk => (
        <small key={risk} className="programmingProfileDirty" role="note" data-programming-risk={risk}>{L(...(RISK_TEXT[risk] ?? [risk, risk]))}</small>
      ))}
      {error && <small className="programmingProfileError" role="alert">{error}</small>}
      {notice && <small className="programmingProfileNotice" role="status" data-programming-profile-notice>{notice}</small>}
      {editable && draft && (
        <ProfileEditor
          draft={draft}
          view={shown.find(item => item.kind === "builtin" && item.base_route_id === draft.baseRouteId)
            ?? selected?.view ?? null}
          dirty={dirty}
          saving={saving}
          disabled={disabled}
          onChange={next => { setDraft(next); setDirty(true); }}
          onSave={() => void save()}
          onClose={() => { setDraft(null); setDirty(false); }}
        />
      )}
    </div>
  );
}

function viewValue(view: ProgrammingProfileView): string {
  return view.kind === "builtin" ? `builtin:${view.base_route_id}` : `user:${view.profile_id}`;
}

/** The one official choice of this IC. A customer Route is never chosen for the user. */
function defaultSelection(views: ProgrammingProfileView[]): ProfileSelection | null {
  const official = views.filter(item => item.kind === "builtin" && !item.base_route_id.startsWith("customer."));
  return official.length === 1 ? { kind: "builtin", routeId: official[0].base_route_id } : null;
}

function builtinLabel(view: ProgrammingProfileView, L: (zh: string, en: string) => string): string {
  return view.official ? `Official Config · ${view.exact_icpn}` : `${view.base_route_id.startsWith("customer.")
    ? L("客戶 Route", "Customer Route") : L("內建", "Built-in")} · ${view.base_route_id}`;
}

function profileSummary(view: ProgrammingProfileView, L: (zh: string, en: string) => string): string {
  const region = view.profile.memory.regions[0];
  const clock = view.profile.provider.settings.swd_clock_hz;
  return [
    view.official ? L("Official Config（唯讀；修改請複製）", "Official Config (read-only; duplicate it to change it)")
      : view.kind === "builtin" ? L("內建（Route 衍生）", "Built-in (Route-derived)") : `${view.display_name} · r${view.revision}`,
    `Route ${view.base_route_id}`,
    `Region ${hex(region.address)} + ${region.size} B`,
    `SWD ${clock ? `${clock / 1000} kHz` : L("Engine 預設", "Engine default")}`,
    ...(view.effective_programming ? [programmingText(view.effective_programming)] : []),
    `${L("允許", "Permits")} ${view.profile.completion.permitted.join("/")}`,
    `SHA256 ${view.snapshot_sha256.slice(0, 12)}`,
  ].join(" · ");
}

function ProfileEditor({ draft, view, dirty, saving, disabled, onChange, onSave, onClose }: {
  draft: Draft;
  /** The base Route's built-in view: its constraints and manufacturer facts. */
  view: ProgrammingProfileView | null;
  dirty: boolean;
  saving: boolean;
  disabled: boolean;
  onChange: (draft: Draft) => void;
  onSave: () => void;
  onClose: () => void;
}) {
  const { locale } = useI18n();
  const L = (zh: string, en: string) => (locale === "zh-TW" ? zh : en);
  const [section, setSection] = useState<Section>("general");
  const constraints = view?.constraints ?? null;
  const document = draft.document;
  const region = document.memory.regions[0];
  const flashWindow = constraints?.memory.flash_window;
  const clockRule = constraints?.provider_settings.swd_clock_hz;
  const [addressText, setAddressText] = useState(hex(region.address));
  const [sizeText, setSizeText] = useState(String(region.size));
  const [clockText, setClockText] = useState(document.provider.settings.swd_clock_hz
    ? String(document.provider.settings.swd_clock_hz / 1000) : "");

  const pacingRule = constraints?.provider_settings.programming_pacing_us;
  const reference = pacingRule?.manufacturer_reference;
  const chosenPacing = document.provider.settings.programming_pacing_us;
  const [pacingText, setPacingText] = useState(chosenPacing == null ? "" : String(chosenPacing));
  const [waitTexts, setWaitTexts] = useState<Record<string, string>>(() => Object.fromEntries(WAIT_FIELDS.map(
    ([name]) => [name, document.provider.settings[name] == null ? "" : String(document.provider.settings[name])])));
  const [timeoutText, setTimeoutText] = useState(draft.job.job_timeout_s == null ? "" : String(draft.job.job_timeout_s));
  const effective = draftProgramming(document.provider.settings, reference?.program_time_us.max ?? null, constraints?.provider_settings);

  const [images, setImages] = useState<{ list: FpgaImageView[]; error: string | null }>({ list: [], error: null });
  useEffect(() => {
    let stopped = false;
    listFpgaImages().then(list => { if (!stopped) setImages({ list, error: null }); },
      reason => { if (!stopped) setImages({ list: [], error: errorText(reason) }); });
    return () => { stopped = true; };
  }, []);
  const base = constraints?.base_route;
  const mock = base?.platform === "mock";
  const fits = (image: FpgaImageView) => image.status !== "INVALID" && image.target.platform === base?.platform
    && String(image.abi_major) === base?.driver_abi.split(":").at(-1);
  const setJob = (patch: Partial<ConfigJob>) => onChange({ ...draft, job: { ...draft.job, ...patch } });

  const jobTimeout = constraints?.parameters?.find(item => item.name === "job_timeout");
  const jobSeconds = draft.job.job_timeout_s ?? jobTimeout?.value;
  // What the pacing alone needs when the whole chosen area is written.
  const pacingSeconds = effective.pacing_us * Math.ceil(region.size / (pacingRule?.write_bytes ?? 2)) / 1e6;
  const configured: Record<string, string> = {
    swd_clock_hz: document.provider.settings.swd_clock_hz
      ? `${document.provider.settings.swd_clock_hz / 1000} kHz` : L("Engine 預設", "Engine default"),
    programming_pacing_us: `${effective.pacing_us} us`,
    busy_check_enable: effective.busy_check ? "ON" : "OFF",
    ...Object.fromEntries(WAIT_FIELDS.map(([name, key, , unit]) => [name, `${effective[key]} ${unit}`])),
    job_timeout: jobSeconds == null ? "" : `${jobSeconds} s`,
  };

  // Client hints only: the Manager re-validates every rule on Save.
  const hints = useMemo(() => {
    const out: string[] = [];
    if (!draft.displayName.trim()) out.push(L("名稱不可空白", "Name is required"));
    if (flashWindow) {
      if (region.address < flashWindow.address || region.address + region.size > flashWindow.address + flashWindow.size) {
        out.push(L("Region 超出原廠 Flash Window", "Region is outside the manufacturer Flash window"));
      }
      if ((region.address - flashWindow.address) % flashWindow.erase_unit || region.size % flashWindow.erase_unit || region.size <= 0) {
        out.push(L(`Region 必須對齊 Erase Unit ${flashWindow.erase_unit} B`, `Region must align to the ${flashWindow.erase_unit} B erase unit`));
      }
    }
    if (!draft.job.operations.some(op => op !== "erase")) out.push(L("Job 設定至少需要 Program 或 Verify", "The Job Settings need Program or Verify"));
    if (draft.job.operations.some(op => !region.operations.includes(op))) out.push(L("Job 設定的操作未被此 Config 允許", "The Job Settings use an operation that this Config does not permit"));
    if (!document.completion.permitted.includes(draft.job.target_finalization)) out.push(L("Job 設定的完成策略未被此 Config 允許", "The Job Settings use a Completion Policy that this Config does not permit"));
    if (!region.operations.some(op => op !== "read")) out.push(L("至少需要一個 E/P/V 操作", "At least one E/P/V operation is required"));
    const clock = document.provider.settings.swd_clock_hz;
    if (clock != null && clockRule && (clock < clockRule.minimum || clock > clockRule.maximum || clock % clockRule.multiple_of)) {
      out.push(L("SWD Clock 超出 Provider 範圍", "SWD clock is outside the Provider range"));
    }
    const pacing = parseNumber(pacingText);
    if (pacingRule && pacingText.trim() && (pacing == null || pacing < pacingRule.minimum || pacing > pacingRule.maximum)) {
      out.push(L(`Pacing 必須是 ${pacingRule.minimum}–${pacingRule.maximum} µs 的整數`,
        `The pacing must be a whole number from ${pacingRule.minimum} to ${pacingRule.maximum} µs`));
    }
    const whole = (label: string, text: string, unit: string, rule: { minimum?: number; maximum?: number } | undefined) => {
      const value = parseNumber(text);
      if (rule?.minimum == null || rule.maximum == null || !text.trim()) return;
      if (value == null || value < rule.minimum || value > rule.maximum) {
        out.push(L(`${label} 必須是 ${rule.minimum}–${rule.maximum} ${unit} 的整數`,
          `${label} must be a whole number from ${rule.minimum} to ${rule.maximum} ${unit}`));
      }
    };
    for (const [name, , label, unit] of WAIT_FIELDS) whole(label, waitTexts[name], unit, constraints?.provider_settings[name]);
    whole("Job Timeout", timeoutText, "s", jobTimeout);
    if (constraints?.provider_settings.busy_polling_interval_us
      && effective.busy_poll_us >= 1000 * Math.min(effective.program_unit_timeout_ms, effective.erase_unit_timeout_ms)) {
      out.push(L("Busy Polling Interval 必須短於兩個 Unit Timeout", "The Busy Polling Interval must be shorter than both unit timeouts"));
    }
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft, flashWindow, clockRule, pacingRule, pacingText, waitTexts, timeoutText, locale]);

  function update(change: (document: ProfileDocument) => ProfileDocument, name = draft.displayName) {
    onChange({ ...draft, displayName: name, document: change(JSON.parse(JSON.stringify(document)) as ProfileDocument) });
  }
  /** One Provider setting; undefined removes it. Every other one stays. */
  function setSetting(name: keyof ProfileDocument["provider"]["settings"], value: number | boolean | undefined) {
    update(next => {
      const others = { ...next.provider.settings };
      delete others[name];
      return { ...next, provider: { ...next.provider,
        settings: value === undefined ? others : { ...others, [name]: value } } };
    });
  }
  function setRegion(patch: Partial<typeof region>) {
    update(next => ({ ...next, memory: { regions: [{ ...next.memory.regions[0], ...patch }] } }));
  }
  function toggleOperation(operation: string) {
    const current = new Set(region.operations);
    if (current.has(operation)) current.delete(operation); else current.add(operation);
    setRegion({ operations: OPERATION_ORDER.filter(item => current.has(item)) });
  }
  function togglePermitted(policy: CompletionPolicy) {
    if (policy === "NO_RESET") return;
    const current = new Set(document.completion.permitted);
    if (current.has(policy)) current.delete(policy); else current.add(policy);
    update(next => ({ ...next, completion: { permitted: COMPLETION_POLICIES.filter(item => current.has(item)) } }));
  }

  const manufacturer = view?.electrical.manufacturer;
  return (
    <section className="programmingProfileEditor" aria-label="Config Editor" data-profile-dirty={dirty ? "true" : "false"}>
      <header>
        <b>{draft.profileId ? L(`編輯 Config · revision ${draft.revision}`, `Edit Config · revision ${draft.revision}`) : L("新 Config", "New Config")}</b>
        {dirty && <span className="programmingProfileDirty" data-profile-dirty-note>{L("未儲存變更不會用於任何 Job", "Unsaved changes are never used by a Job")}</span>}
      </header>
      <div className="programmingProfileTabs" role="tablist" aria-label="Config Editor sections">
        {SECTIONS.map(item => (
          <button key={item} type="button" role="tab" aria-selected={section === item} data-profile-section={item}
            onClick={() => setSection(item)}>{L(...SECTION_LABELS[item])}</button>
        ))}
      </div>
      <div className="programmingProfileSection" role="tabpanel">
        {section === "general" && (
          <dl>
            <dt>{L("名稱", "Display name")}</dt>
            <dd><input aria-label="Profile display name" maxLength={96} value={draft.displayName} disabled={disabled}
              onChange={event => onChange({ ...draft, displayName: event.target.value })} /></dd>
            <dt>Exact ICPN</dt><dd>{document.identity.manufacturer_icpn} <small>{L("（唯讀，Catalog 權威）", "(read-only, Catalog authority)")}</small></dd>
            <dt>Base Route</dt><dd>{draft.baseRouteId} · {constraints?.base_route.platform} · {constraints?.base_route.site_interface}</dd>
            <dt>Provider</dt><dd>{document.provider.id} · {constraints?.base_route.driver_abi}</dd>
          </dl>
        )}
        {section === "operations" && (
          <div className="programmingProfileChecks" role="group" aria-label="Profile permitted operations">
            {OPERATION_ORDER.map(operation => {
              const supported = constraints?.memory.operations.includes(operation) ?? false;
              return (
                <label key={operation} title={supported ? "" : L("Route 未支援", "Not in the Route")}>
                  <input type="checkbox" aria-label={`Profile operation ${operation}`} checked={region.operations.includes(operation)}
                    disabled={disabled || !supported} onChange={() => toggleOperation(operation)} />
                  {operation.toUpperCase()}{supported ? "" : " · UNSUPPORTED"}
                </label>
              );
            })}
            <small>{L("每個 Job 仍由 Job Binding 指定一個合法 Range；此處只限制允許的操作。", "Each Job still addresses one legal Range through its Job Binding; this only limits what is permitted.")}</small>
          </div>
        )}
        {section === "memory" && (
          <div className="programmingProfileMemory">
            <p>{L("原廠 Flash Window（唯讀）", "Manufacturer Flash window (read-only)")}: {flashWindow ? `${hex(flashWindow.address)} + ${flashWindow.size} B · Erase ${flashWindow.erase_unit} B · Program ${flashWindow.program_unit} B` : "—"}</p>
            <label>Region ID<input value={region.id} disabled aria-label="Region ID" /></label>
            <label>{L("起始位址", "Address")}<input aria-label="Region address" value={addressText} disabled={disabled}
              onChange={event => { setAddressText(event.target.value); const parsed = parseNumber(event.target.value); if (parsed != null) setRegion({ address: parsed }); }} /></label>
            <label>{L("大小（Bytes）", "Size (bytes)")}<input aria-label="Region size" value={sizeText} disabled={disabled}
              onChange={event => { setSizeText(event.target.value); const parsed = parseNumber(event.target.value); if (parsed != null) setRegion({ size: parsed }); }} /></label>
            <p>{L("結束位址", "End")}: {hex(region.address + region.size)}</p>
            <ul aria-label="Other memory backends">
              {Object.entries(constraints?.memory.backends ?? {}).map(([name, state]) => <li key={name}>{name}: {state}</li>)}
            </ul>
          </div>
        )}
        {section === "provider" && (
          <div className="programmingProfileProvider">
            <label>SWD Clock (kHz)
              <input aria-label="SWD clock kHz" inputMode="numeric" placeholder={L("Engine 預設", "Engine default")} value={clockText} disabled={disabled}
                onChange={event => {
                  setClockText(event.target.value);
                  const khz = parseNumber(event.target.value);
                  setSetting("swd_clock_hz", khz == null ? undefined : khz * 1000);
                }} />
            </label>
            <table aria-label="SWD clock limits">
              <tbody>
                <tr><th>{L("原廠限制", "Manufacturer limit")}</th><td>{clockRule?.manufacturer_limit ?? L("無原廠證據（未宣告）", "No manufacturer evidence (not declared)")}</td></tr>
                <tr><th>{L("Provider 支援範圍", "Provider range")}</th><td>{clockRule ? `${clockRule.minimum / 1000}–${clockRule.maximum / 1000} kHz, step ${clockRule.multiple_of / 1000} kHz` : "—"}</td></tr>
                <tr><th>{L("Route 設定", "Route value")}</th><td>{clockRule?.route_value ? `${clockRule.route_value / 1000} kHz` : L("Engine 預設", "Engine default")}</td></tr>
                <tr><th>{L("使用者選擇", "User value")}</th><td>{document.provider.settings.swd_clock_hz ? `${document.provider.settings.swd_clock_hz / 1000} kHz` : L("Engine 預設", "Engine default")}</td></tr>
              </tbody>
            </table>
            {pacingRule && <>
              <label>Programming Pacing (µs)
                <input aria-label="Programming pacing us" inputMode="numeric" placeholder={String(pacingRule.default)} value={pacingText} disabled={disabled}
                  onChange={event => {
                    setPacingText(event.target.value);
                    setSetting("programming_pacing_us", parseNumber(event.target.value) ?? undefined);
                  }} />
              </label>
              <label className="programmingProfileCheck">
                <input type="checkbox" aria-label="BSY check" disabled={disabled}
                  checked={document.provider.settings.busy_check_enable ?? true}
                  onChange={event => setSetting("busy_check_enable", event.target.checked)} />
                BSY Check
              </label>
              {WAIT_FIELDS.map(([name, , label, unit]) => {
                const rule = constraints?.provider_settings[name];
                return rule && (
                  <label key={name}>{label} ({unit})
                    <input aria-label={label} inputMode="numeric" placeholder={String(rule.default)} value={waitTexts[name]} disabled={disabled}
                      onChange={event => {
                        setWaitTexts({ ...waitTexts, [name]: event.target.value });
                        setSetting(name, parseNumber(event.target.value) ?? undefined);
                      }} />
                    <small>{rule.minimum}–{rule.maximum} {unit}{rule.manufacturer_reference
                      ? L(`；原廠最長 ${rule.manufacturer_reference.longest_ms} ms（${rule.manufacturer_reference.source}）`,
                        `; manufacturer's longest ${rule.manufacturer_reference.longest_ms} ms (${rule.manufacturer_reference.source})`) : ""}</small>
                  </label>
                );
              })}
              <p data-effective-programming>{L("實際生效", "Effective")}: {programmingText(effective)} · {flashWaitsText(effective)}
                {effective.pacing_us === 0 && document.provider.settings.busy_check_enable === false
                  ? L("（Pacing 為 0 時一律啟用 BSY Check）", " (a pacing of 0 always turns the BSY check on)") : ""}</p>
              {shownRisks(effective.risks).map(risk => (
                <p key={risk} className="programmingProfileDirty" role="note" data-programming-risk={risk}>{L(...(RISK_TEXT[risk] ?? [risk, risk]))}</p>
              ))}
              {jobSeconds != null && pacingSeconds > jobSeconds && (
                <p className="programmingProfileDirty" role="note" data-pacing-time>{L(
                  `此 Pacing 寫滿所選區域至少需要 ${Math.ceil(pacingSeconds)} 秒，但一個 Job 只有 ${jobSeconds} 秒；較大的檔案會在 START 前被拒絕`,
                  `At this pacing the whole chosen area needs at least ${Math.ceil(pacingSeconds)} s, but one Job has ${jobSeconds} s; a larger file is refused before START`)}</p>
              )}
            </>}
            <p data-manufacturer-reference>{L("原廠燒錄時間（唯讀參考）", "Manufacturer program time (read-only reference)")}: {reference
              ? `${reference.program_time_us.min} / ${reference.program_time_us.typical} / ${reference.program_time_us.max} µs (min / typ / max) · ${reference.conditions} · ${reference.source}`
              : "NOT_DECLARED"}</p>
            {constraints?.parameters && (
              <details>
                <summary>{L("全部時序參數", "All timing parameters")}</summary>
                <table aria-label="Timing parameters">
                  <tbody>
                    {constraints.parameters.map(item => (
                      <tr key={item.name}><th>{item.name}</th><td data-parameter-state={item.state}>{item.state}</td>
                        <td>{item.state === "CONFIGURABLE" ? configured[item.name] ?? "" : item.value == null ? "" : `${item.value} ${item.unit ?? ""}`}</td></tr>
                    ))}
                  </tbody>
                </table>
              </details>
            )}
            <p>{L("唯讀", "Read-only")}: Target CFG {constraints?.read_only_settings.target_config}</p>
          </div>
        )}
        {section === "completion" && (
          <div className="programmingProfileChecks" role="group" aria-label="Profile permitted completion policies">
            {COMPLETION_POLICIES.map(policy => {
              const routeAllows = constraints?.completion.route_permitted.includes(policy) ?? policy === "NO_RESET";
              return (
                <label key={policy}>
                  <input type="checkbox" aria-label={`Permit ${policy}`} checked={document.completion.permitted.includes(policy)}
                    disabled={disabled || policy === "NO_RESET" || !routeAllows} onChange={() => togglePermitted(policy)} />
                  {policy}{policy === "NO_RESET" ? L("（固定預設）", " (fixed default)") : routeAllows ? "" : L(" · Route 未授權", " · not permitted by the Route")}
                </label>
              );
            })}
            <small>{L("勾選只代表「允許」；每個 Job 仍須明確選擇。READ 永遠 NO_RESET。", "A check only permits a policy; every Job still chooses explicitly. READ is always NO_RESET.")}</small>
          </div>
        )}
        {section === "job" && (
          <div className="programmingProfileMemory">
            <label>FPGA Image
              <select aria-label="Config FPGA Image" value={draft.job.fpga_package_sha256 ?? ""} disabled={disabled || mock}
                onChange={event => setJob({ fpga_package_sha256: event.target.value || null })}>
                <option value="">{mock ? L("Mock PPU 沒有 FPGA", "A Mock PPU has no FPGA") : L("未選擇（不能建立 Project）", "Not chosen (no Project can be made)")}</option>
                {draft.job.fpga_package_sha256 && !images.list.some(item => item.fpga_package_sha256 === draft.job.fpga_package_sha256)
                  && <option value={draft.job.fpga_package_sha256}>{draft.job.fpga_package_sha256.slice(0, 12)}</option>}
                {images.list.map(item => (
                  <option key={item.fpga_package_sha256} value={item.fpga_package_sha256} disabled={!fits(item)}>
                    {item.status === "INVALID" ? `${item.fpga_package_sha256.slice(0, 12)} · INVALID (${item.reason})`
                      : `${item.image_id} · ${item.version} · ${item.origin.toUpperCase()}${fits(item) ? "" : L(" · 不相容", " · not compatible")}`}
                  </option>
                ))}
              </select>
            </label>
            {images.error && <small className="programmingProfileError" role="alert">{images.error}</small>}
            <div className="programmingProfileChecks" role="group" aria-label="Config operations">
              {SEQUENCE_OPERATIONS.map(operation => (
                <label key={operation}>
                  <input type="checkbox" aria-label={`Config runs ${operation}`} checked={draft.job.operations.includes(operation)}
                    disabled={disabled || (!region.operations.includes(operation) && !draft.job.operations.includes(operation))}
                    onChange={() => setJob({ operations: SEQUENCE_OPERATIONS.filter(item => (item === operation) !== draft.job.operations.includes(item)) })} />
                  {operation.toUpperCase()}
                </label>
              ))}
            </div>
            {!effective.busy_check && draft.job.operations.includes("program") && !draft.job.operations.includes("verify")
              && <p className="programmingProfileDirty" role="note" data-programming-risk="BUSY_CHECK_OFF_NO_VERIFY">{L(...RISK_TEXT.BUSY_CHECK_OFF_NO_VERIFY)}</p>}
            <label>{L("完成策略", "Completion Policy")}
              <select aria-label="Config Completion Policy" value={draft.job.target_finalization} disabled={disabled}
                onChange={event => setJob({ target_finalization: event.target.value as CompletionPolicy })}>
                {COMPLETION_POLICIES.map(policy => <option key={policy} value={policy} disabled={!document.completion.permitted.includes(policy)}>{policy}</option>)}
              </select>
            </label>
            <label>Job Retry
              <select aria-label="Config Job Retry" value={draft.job.retry_limit} disabled={disabled}
                onChange={event => setJob({ retry_limit: Number(event.target.value) })}>
                {Array.from({ length: MAX_RETRY_LIMIT + 1 }, (_, count) => <option key={count} value={count}>{count}</option>)}
              </select>
            </label>
            {jobTimeout?.minimum != null && (
              <label>Job Timeout (s)
                <input aria-label="Config Job Timeout" inputMode="numeric" placeholder={String(jobTimeout.value)} value={timeoutText} disabled={disabled}
                  onChange={event => {
                    setTimeoutText(event.target.value);
                    setJob({ job_timeout_s: parseNumber(event.target.value) ?? undefined });
                  }} />
                <small>{L(`${jobTimeout.minimum}–${jobTimeout.maximum} 秒；一個 Job 從開始到結束的時間上限`,
                  `${jobTimeout.minimum}–${jobTimeout.maximum} s; the longest time for one Job from start to end`)}</small>
              </label>
            )}
            <small>{L("Job Retry 是明確 FAIL 後的新 Job；與 Job 內部的 SWD WAIT Retry 無關。", "Job Retry is a new Job after a definite FAIL. It is not the SWD WAIT retry inside a Job.")}</small>
          </div>
        )}
        {section === "electrical" && (
          <div className="programmingProfileElectrical">
            <p>{L("原廠電氣規格（唯讀）", "Manufacturer electrical specification (read-only)")}: {manufacturer?.state === "RESOLVED"
              ? `${manufacturer.manufacturer_baseline_id} · VDD ${manufacturer.operating_vdd_v?.min ?? "?"}–${manufacturer.operating_vdd_v?.max ?? "?"} V · Programming VDD ${manufacturer.programming?.vdd_programming_v?.min ?? "?"}–${manufacturer.programming?.vdd_programming_v?.max ?? "?"} V`
              : manufacturer?.state ?? "—"}</p>
            <label>
              <input type="checkbox" aria-label="Reference manufacturer baseline" disabled={disabled || manufacturer?.state !== "RESOLVED"}
                checked={document.electrical_evidence != null}
                onChange={event => update(next => {
                  const copy = { ...next };
                  if (event.target.checked && manufacturer?.manufacturer_baseline_id && manufacturer.sha256) {
                    copy.electrical_evidence = { manufacturer_baseline_id: manufacturer.manufacturer_baseline_id, sha256: manufacturer.sha256 };
                  } else delete copy.electrical_evidence;
                  return copy;
                })} />
              {L("引用原廠基準（只存 Reference，不複製規格）", "Reference the manufacturer baseline (reference only, never a copy)")}
            </label>
            <label>{L("電源來源（使用者要求）", "Power source (requested)")}
              <select aria-label="Power source" value={document.hardware.power_source} disabled={disabled}
                onChange={event => update(next => ({ ...next, hardware: { power_source: event.target.value as ProfileDocument["hardware"]["power_source"] } }))}>
                {Object.entries(constraints?.power_sources ?? { external: "SUPPORTED" }).map(([name, state]) => (
                  <option key={name} value={name} disabled={state !== "SUPPORTED"}>{name}{state !== "SUPPORTED" ? ` · ${state}` : ""}</option>
                ))}
              </select>
            </label>
            <table aria-label="Site hardware capability">
              <tbody>
                {Object.entries(view?.electrical.site_hardware ?? {}).map(([name, item]) => (
                  <tr key={name}><th>{name}</th><td data-capability-state={item.state}>{item.state}</td><td>{item.reason}</td></tr>
                ))}
                <tr><th>{L("電氣相容性", "Electrical compatibility")}</th><td>{view?.electrical.electrical_compatibility ?? "NOT_EVALUATED"}</td><td /></tr>
                <tr><th>{L("實際量測", "Measurement")}</th><td>{view?.electrical.measurement ?? "NOT_MEASURED"}</td><td /></tr>
              </tbody>
            </table>
          </div>
        )}
      </div>
      {hints.length > 0 && <ul className="programmingProfileHints" aria-label="Profile validation hints">{hints.map(item => <li key={item}>{item}</li>)}</ul>}
      <footer>
        <button type="button" data-profile-action="save" disabled={disabled || saving || !dirty || hints.length > 0} onClick={onSave}>
          {saving ? L("儲存中…", "Saving…") : L("儲存", "Save")}
        </button>
        <button type="button" data-profile-action="close" onClick={onClose}>{dirty ? L("捨棄", "Discard") : L("關閉", "Close")}</button>
      </footer>
    </section>
  );
}
