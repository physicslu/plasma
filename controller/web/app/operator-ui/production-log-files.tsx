"use client";

import { useCallback, useState } from "react";
import {
  deleteProductionLogFile,
  downloadProductionLogFile,
  listProductionLogFiles,
  startNewProductionLogFile,
  type ProductionLogFile,
} from "./production-log-api";

function size(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${bytes} B`;
}

/**
 * The Controller's production log files: list, download, start a new file,
 * and delete a file the Manager reports CLOSED. ACTIVE and PROTECTED files
 * (Recovery, UNKNOWN, unacknowledged or unfinished work) cannot be deleted;
 * the Manager refuses them whatever this view shows.
 *
 * `alias`: the PPU this Console acts for; its maintenance capability
 * authorises the mutations. Without one, the file list is read-only.
 */
export function ProductionLogFiles({ alias }: { alias: string | null }) {
  const [files, setFiles] = useState<ProductionLogFile[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setFiles(await listProductionLogFiles());
      setMessage(null);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Production log files are unavailable");
    }
  }, []);

  async function act(action: () => Promise<unknown>, done: string) {
    setBusy(true);
    try {
      await action();
      await refresh();
      setMessage(done);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Production log request failed");
    } finally {
      setBusy(false);
    }
  }

  async function download(name: string) {
    await act(async () => {
      const blob = await downloadProductionLogFile(name);
      const url = window.URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = name;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => window.URL.revokeObjectURL(url), 0);
    }, `Downloaded ${name}`);
  }

  function remove(name: string) {
    if (!alias) return;
    if (!window.confirm(`Delete production log file ${name}? This cannot be undone.`)) return;
    void act(() => deleteProductionLogFile(name, alias), `Deleted ${name}`);
  }

  return (
    <details
      className="operatorLogFiles"
      onToggle={event => { if ((event.currentTarget as HTMLDetailsElement).open) void refresh(); }}
    >
      <summary>Log files</summary>
      <div className="operatorLogFileActions">
        <button type="button" disabled={busy} onClick={() => void refresh()}>Refresh</button>
        <button
          type="button"
          disabled={busy || !alias}
          title={alias ? undefined : "Select a PPU to manage log files"}
          onClick={() => void act(() => startNewProductionLogFile(alias as string), "New log file started")}
        >
          New log file
        </button>
      </div>
      {message ? <p role="status">{message}</p> : null}
      <table aria-label="Production log files">
        <thead>
          <tr><th>File (UTC)</th><th>Size</th><th>State</th><th /></tr>
        </thead>
        <tbody>
          {(files ?? []).map(file => (
            <tr key={file.name} data-state={file.state}>
              <td>{file.name}</td>
              <td>{size(file.size)}</td>
              <td title={file.reason ?? undefined}>{file.state}</td>
              <td>
                <button type="button" disabled={busy} onClick={() => void download(file.name)}>Download</button>
                <button
                  type="button"
                  disabled={busy || !alias || !file.deletable}
                  title={file.deletable ? undefined : file.reason ?? undefined}
                  onClick={() => remove(file.name)}
                >
                  Delete
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </details>
  );
}
