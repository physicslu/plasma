"use client";

import { useRef, useState } from "react";
import { useI18n } from "../i18n";
import {
  EXPORT_EXTENSION, exportProject, makeProject, openProject,
  type ConfigJob, type CustomerRoute, type EffectiveProgramming, type ProgrammingProfileView, type ProgrammingRoute,
  type ProgrammingSource, type ProjectConfig, type ProjectFile,
} from "../engineering/bundle-programming-api";
import {
  errorText, programmingRows, selectedProfileOf, type ProfileSelection, type SelectedProfile,
} from "../engineering/programming-profile-editor";
import type { RoutesState } from "../programming/managed-programming";
import { saveFilePicker, writeFile } from "./save-file";

// #2052. A Project is one file that the user keeps, and it decides everything
// but the Sites and the Batch Policy. The browser never reads or changes what is
// inside it: the Manager makes the file and proves it again at each use.

/** Not .zip: some browsers unpack a downloaded .zip on their own. */
const EXTENSION = ".plasma";
/** What one request can carry; the Manager checks the exact limit of each kind. */
const MAX_PROJECT_BYTES = (29 * 1024 * 1024 - 64 * 1024) / 4 * 3;

/** `handle`: where Save writes again; null: the browser cannot, so Save asks or downloads. */
export type OpenProject = ProjectFile & { handle: FileSystemFileHandle | null };

export type RunSetup = {
  /** The Config a Job names itself; null: the built-in one, or decided by the Project. */
  profile: SelectedProfile | null;
  /** The settings that are fixed; null: the operator still chooses them for this Batch. */
  job: ConfigJob | null;
  effective: EffectiveProgramming | null;
  route: Extract<CustomerRoute, { status: "VALID" }> | null;
  routes: ProgrammingRoute[] | null;
  /** OFFICIAL, CUSTOMER / NOT QUALIFIED, or null for a plain built-in Profile. */
  qualification: string | null;
  name: string | null;
  block: { label: string; reason: string } | null;
};

/**
 * Everything one START takes from the chosen source. A Config, Route or Project
 * that is not there any more blocks the START; nothing is ever used in its place.
 */
export function runSetup({ source, project, file, views, selection, state }: {
  source: ProgrammingSource; project: OpenProject | null; file: File | null;
  views: ProgrammingProfileView[]; selection: ProfileSelection | null; state: RoutesState | null;
}): RunSetup {
  const direct = source === "image" || source === "bundle";
  const opened = source === "project" ? project?.view ?? null : null;
  const selected = opened || source === "quick" ? null : selectedProfileOf(views, selection);
  const official = views.find(item => item.kind === "builtin" && item.official && item.job) ?? null;
  const view = source === "quick" ? official : selected?.view ?? null;
  const job = opened?.job ?? (view && (!direct || view.kind === "user") ? view.job ?? null : null);
  const routeId = opened?.route.route_id ?? view?.base_route_id
    ?? (direct && selection?.kind === "builtin" ? selection.routeId : null);
  const named = routeId?.startsWith("customer.") ? routeId : null;
  const route = (state?.customerRoutes ?? []).flatMap(item => item.status === "VALID" && item.route_id === named
    && (!opened || item.route_sha256 === opened.route.route_sha256) ? [item] : [])[0] ?? null;
  const block = (() => {
    if (source === "project" && !opened) {
      return { label: "PROJECT REQUIRED", reason: "Open a Project file, or make one from a Config and a Programming Image file and save it." };
    }
    if (opened && file) {
      return { label: "PROJECT NOT SAVED", reason: "The new Programming Image is not in the Project yet. Save the Project first." };
    }
    if (source === "quick" && !official) {
      return { label: "NO OFFICIAL CONFIG", reason: "PLASMA has no Official Config for this IC on this PPU. Use a Project." };
    }
    if (direct && selection && !selected) {
      return { label: "CONFIG UNAVAILABLE", reason: "The selected Config is not available. Select one again; nothing is used in its place." };
    }
    if (named && !route) {
      return { label: "CUSTOMER ROUTE UNAVAILABLE", reason: `${named} is not on this Controller as it was chosen. Nothing is used in its place.` };
    }
    if (direct && job?.fpga_package_sha256) {
      return { label: "PROJECT REQUIRED", reason: "This Config names its FPGA Image. Choose Project as the source and save it with your Programming Image; only then is that Image checked." };
    }
    return null;
  })();
  return { profile: selected, job, route, block,
    routes: named ? route ? [route] : [] : state?.routes ?? null,
    effective: opened?.effective_programming ?? view?.effective_programming ?? null,
    qualification: opened?.qualification ?? route?.qualification ?? (view?.official ? "OFFICIAL"
      : view?.kind === "user" ? "CUSTOMER / NOT QUALIFIED" : null),
    name: opened ? opened.config.kind === "customer" ? `${opened.config.display_name} · r${opened.config.revision}` : "Official Config"
      : view ? view.official ? "Official Config" : view.display_name : null };
}

/** The rows of the START confirmation that name what runs. */
export function setupRows(setup: RunSetup, project: OpenProject | null, operations: readonly string[] | null,
  locale: string): [string, string][] {
  return [
    ...(project ? [["Project", project.filename], [locale === "zh-TW" ? "燒錄映像" : "Programming Image",
      `${project.view.programming_image.filename} · ${project.view.programming_image.size} B · SHA256 ${project.view.programming_image.sha256.slice(0, 12)}`],
    ["FPGA Image", project.view.fpga_image?.image_id ?? "—"]] as [string, string][] : []),
    ["Config", setup.name ?? "Default"],
    ...(setup.qualification ? [[locale === "zh-TW" ? "資格" : "Qualification", setup.qualification]] as [string, string][] : []),
    ...(setup.route ? [["Route", `${setup.route.route_id} · ${setup.route.qualification} · SHA256 ${setup.route.route_sha256.slice(0, 12)}`]] as [string, string][] : []),
    ...programmingRows(setup, operations, locale),
  ];
}

/** The fixed settings in one line, so an operator sees what will run. */
export function SetupSummary({ setup, project }: { setup: RunSetup; project: OpenProject | null }) {
  const { locale } = useI18n();
  if (!setup.job) return null;
  return (
    <dl className="programmingProjectSummary" data-programming-setup>
      {[...setupRows(setup, project, setup.job.operations, locale),
        [locale === "zh-TW" ? "操作" : "Operations", setup.job.operations.join(" → ").toUpperCase()],
        ["Completion", setup.job.target_finalization],
        ["Job Retry", String(setup.job.retry_limit)],
        ...(setup.job.job_timeout_s == null ? [] : [["Job Timeout", `${setup.job.job_timeout_s} s`]])].map(([label, value], index) => (
        <div key={`${label}-${index}`}><dt>{label}</dt><dd>{value}</dd></div>
      ))}
    </dl>
  );
}

/**
 * New / Open / Save / Save As, as in any editor. `config` null: PMode, which only
 * opens. The folder, the name and the copies belong to the user and the system.
 */
export function ProjectFiles({ alias, disabled, project, onProject, file, icpn, config }: {
  alias: string | null;
  disabled: boolean;
  project: OpenProject | null;
  /** Also clears the chosen Programming Image: it is in the file now, or belongs to another one. */
  onProject: (project: OpenProject | null) => void;
  file: File | null;
  icpn: string | null;
  config?: { value: ProjectConfig | null; reason: string } | null;
}) {
  const { locale } = useI18n();
  const L = (zh: string, en: string) => (locale === "zh-TW" ? zh : en);
  const input = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ text: string; error: boolean } | null>(null);
  const missing = !file && !project ? L("請選擇燒錄映像檔。", "Choose a Programming Image file.")
    : !project && !config?.value ? config?.reason ?? "" : null;

  async function act(work: (ppu: string) => Promise<string | null>) {
    if (!alias || busy) return;
    setBusy(true);
    setNotice(null);
    try {
      const text = await work(alias);
      setNotice(text ? { text, error: false } : null);
    } catch (reason) {
      setNotice({ text: errorText(reason), error: true });
    } finally {
      setBusy(false);
    }
  }

  const open = (picked: File) => act(async ppu => {
    if (picked.size > MAX_PROJECT_BYTES) throw new Error(L("檔案超過 Project 的大小上限。", "The file is larger than a Project can be."));
    const opened = await openProject(ppu, picked);
    onProject({ ...opened, handle: null });
    return opened.filename === picked.name ? L(`已開啟 ${picked.name}`, `Opened ${picked.name}`)
      : L(`已匯入 ${picked.name}`, `Imported ${picked.name}`);
  });

  /** Writes a file where the user wants it; null: the user closed the dialog. */
  async function put(base64: string, suggestedName: string, extension: string, known: FileSystemFileHandle | null) {
    const blob = new Blob([Uint8Array.from(atob(base64), char => char.charCodeAt(0))], { type: "application/octet-stream" });
    let handle = known;
    const picker = saveFilePicker();
    if (!handle && picker) {
      try {
        handle = await picker({ suggestedName, types: [{ description: "PLASMA Project", accept: { "application/octet-stream": [extension] } }] });
      } catch (reason) {
        const name = (reason as { name?: string } | null)?.name;
        if (name === "AbortError") return null;
        if (name !== "SecurityError") throw reason;
        // The browser allows no picker here: the file goes to its download folder.
      }
    }
    if (handle) await writeFile(handle, blob);
    else {
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = suggestedName;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
    }
    return { filename: handle?.name ?? suggestedName, handle };
  }

  const exportFile = () => act(async ppu => {
    const written = await put(await exportProject(ppu, project!),
      `${project!.filename.replace(/\.[^.]*$/, "")}${EXPORT_EXTENSION}`, EXPORT_EXTENSION, null);
    return written ? L(`已匯出 ${written.filename}`, `Exported ${written.filename}`) : L("未匯出。", "Not exported.");
  });

  const save = (saveAs: boolean) => act(async ppu => {
    // Unchanged: exactly the same bytes. Otherwise the Manager makes the new file.
    const made = project && !file ? project : await makeProject(ppu, project?.view.icpn ?? icpn!,
      project ? { project_base64: project.base64 } : config!.value!, file!);
    const written = await put(made.base64, project?.filename ?? `${(file!.name.replace(/\.[^.]*$/, "") || "project")}${EXTENSION}`,
      EXTENSION, saveAs ? null : project?.handle ?? null);
    if (!written) return L("未儲存。", "Not saved.");
    const { filename, handle } = written;
    // Only what was written is what a START may run.
    onProject({ view: made.view, base64: made.base64, filename, handle });
    return handle ? L(`已儲存 ${filename}`, `Saved ${filename}`)
      : L(`已交給瀏覽器下載：${filename}`, `Given to the browser as a download: ${filename}`);
  });

  const off = disabled || busy || !alias;
  return (
    <div className="programmingProjectFiles" role="group" aria-label="Project file">
      {config !== undefined && <button type="button" disabled={off} onClick={() => { onProject(null); setNotice(null); }}>{L("新增 Project", "New Project")}</button>}
      <button type="button" disabled={off} onClick={() => input.current?.click()}>{L("開啟 Project…", "Open Project…")}</button>
      {config !== undefined && <>
        <button type="button" disabled={off || Boolean(missing)} title={missing ?? undefined} onClick={() => void save(false)}>{L("儲存 Project", "Save Project")}</button>
        <button type="button" disabled={off || Boolean(missing)} title={missing ?? undefined} onClick={() => void save(true)}>{L("另存 Project…", "Save As…")}</button>
        {project?.view.fpga_image && <button type="button" disabled={off || Boolean(file)}
          title={L("包含燒錄程式，可在另一台 Controller 開啟", "With its programming engine, for another Controller")}
          onClick={() => void exportFile()}>{L("匯出 Project…", "Export Project…")}</button>}
      </>}
      <input ref={input} type="file" hidden disabled={off} aria-label="Project file to open" accept={`${EXTENSION},${EXPORT_EXTENSION},application/octet-stream`}
        onChange={event => { const picked = event.target.files?.[0]; event.target.value = ""; if (picked) void open(picked); }} />
      <b data-project-name>{project ? `${project.filename}${file ? " *" : ""}` : L("沒有開啟的 Project", "No Project open")}</b>
      {config && missing && <small>{missing}</small>}
      {notice && <small role={notice.error ? "alert" : "status"} data-project-notice className={notice.error ? "programmingProfileError" : "programmingProfileNotice"}>{notice.text}</small>}
    </div>
  );
}
