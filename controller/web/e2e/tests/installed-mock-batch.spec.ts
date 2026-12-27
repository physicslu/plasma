import { expect, test, type APIRequestContext } from "@playwright/test";
import {
  batchRuns, managed, managerBatch, mockSite, observeManagedTraffic, selectMockProductionSet,
  settledManagerBatch, type BatchUnit, type BatchView,
} from "./mock-cd-managed-helpers";
import { confirmProgrammingStart } from "./programming-job-test-helpers";

const logs = "/api/manager/programming/production-log";

type DurableEntry = {
  event: string;
  seq: number;
  data: {
    entity?: string;
    key?: string;
    close?: boolean;
    set?: { outcome?: string };
    evidence?: { outcome?: string; run_id?: string; job_id?: string; ppu_alias?: string; site_id?: number };
    evidence_sha256?: string;
  };
};

function parseDurableEvent(line: string): DurableEntry {
  const tab = line.indexOf("\t");
  const header = /^(\S+) (\d+) (INFO|WARN|ERROR) (USR|NET|DAT|PPU|SYS) ([A-Z][A-Z0-9_]*(?:\.[A-Z][A-Z0-9_]*)+) /.exec(line);
  if (!header || tab < header[0].length) throw new Error("Malformed Unified Event Log v2 record");
  return { seq: Number(header[2]), event: header[5], data: JSON.parse(line.slice(tab + 1)) };
}

/** The full JSON is read as Console history: the files and their download are the
 *  permanent record, which keeps every text but not the recovery data (#1957). */
async function durableRecords(request: APIRequestContext): Promise<DurableEntry[]> {
  const listing = await request.get(`${logs}/files`);
  expect(listing.ok(), "Manager can list its durable Production Log").toBeTruthy();
  const { files } = await listing.json() as { files: { name: string }[] };
  const days = [...new Set(files.map(({ name }) => `${name.slice(0, 4)}-${name.slice(4, 6)}-${name.slice(6, 8)}`))];
  const records: DurableEntry[] = [];
  for (const day of days) {
    for (let before: number | null = 0; before !== null;) {
      const response = await request.get(`${logs}/events?date=${day}&before=${before}&limit=500`);
      expect(response.ok(), `read durable log of ${day}`).toBeTruthy();
      const page = await response.json() as { events: { line: string }[]; next_before: number | null };
      records.push(...page.events.map(({ line }) => parseDurableEvent(line)));
      before = page.next_before;
    }
  }
  return records.sort((a, b) => a.seq - b.seq);
}

test("Control Station executes a real managed Mock Site Batch and writes durable evidence", async ({ page, request }, info) => {
  const installed = process.env.PLASMA_INSTALLED_MOCK_FLEET === "8x8";
  // Keep the single-Site Linux smoke. The installed MSI must exercise the
  // explicitly expected 64 distinct targets in ONE real Browser Batch.
  test.setTimeout(installed ? 600_000 : 180_000);
  const targets = installed
    ? Array.from({ length: 8 }, (_, ppu) => ({
        ppu_alias: `mock-ppu-${String(ppu + 1).padStart(2, "0")}`,
        site_ids: Array.from({ length: 8 }, (_, site) => site + 1),
      }))
    : [{ ppu_alias: managed.ppuA, site_ids: [1] }];
  const expectedUnits = targets.flatMap(target =>
    target.site_ids.map(site_id => ({ ppu_alias: target.ppu_alias, site_id })));
  const traffic = observeManagedTraffic(page); // observe the installed BFF, never intercept it
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  const workspace = await selectMockProductionSet(page, targets, installed ? 8 : 2);
  await expect(workspace.getByText("MOCK RESULT · Simulation only")).toBeVisible();
  await expect(workspace.locator('[data-kpi="production-sites"] b')).toHaveText(String(expectedUnits.length));
  for (const { ppu_alias } of targets) {
    await expect(workspace.locator(".productionTreePpu").filter({ hasText: ppu_alias })).toContainText("MOCK ·");
    await expect.poll(async () => {
      const response = await request.get(`/api/manager/registry/${encodeURIComponent(ppu_alias)}/bootstrap`);
      if (!response.ok()) return null;
      return (await response.json()).pairing;
    }, { timeout: 30_000 }).toMatchObject({ paired: true, device_authenticated: true, ppu_class: "mock" });
  }
  const operations = ["erase", "program", "verify"];
  {
    // Exercise the same recovery on Linux CI and the installed Windows MSI.
    // Issue only a real Start token, never a Batch, then reproduce a Console
    // session that lost the Start answer. No API interception or fake journal.
    const held = await page.evaluate(async (alias) => {
      const response = await fetch(`/api/manager/programming/starts?ppu_alias=${encodeURIComponent(alias)}`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({kind: "batch"}),
      });
      if (!response.ok) throw new Error(`issue Start returned HTTP ${response.status}`);
      const answer = await response.json();
      const id = answer.start?.start_id;
      if (typeof id !== "string" || !/^[a-f0-9]{32}$/.test(id)) throw new Error("missing Start identity");
      sessionStorage.setItem("plasma-managed-production-start-v1", id);
      return id;
    }, targets[0].ppu_alias);
    await page.reload();
    const reconcile = workspace.getByTestId("reconcile-managed-start");
    const voidButton = workspace.getByTestId("void-managed-start");
    await expect(reconcile).toBeVisible({timeout: 30_000});
    await expect(reconcile).toBeEnabled({timeout: 30_000});
    // Workspace settings are in memory, not persistent across a hard reload.
    // Recovery MUST work with zero selected Sites, without inventing a Batch.
    await expect(workspace.locator('[data-kpi="production-sites"] b')).toHaveText("0");
    const before = await request.get(`/api/manager/programming/starts/${held}`);
    expect(before.ok()).toBeTruthy();
    expect((await before.json()).reconciliation).toMatchObject({
      start_id: held, kind: "batch", state: "ACCEPTANCE_PENDING",
      reason: "START_STILL_ADMISSIBLE", run: null, batch: null,
    });
    await expect(voidButton).toHaveCount(0);
    await reconcile.click();
    await expect(voidButton).toBeEnabled();
    expect(traffic.batches).toEqual([]);
    await voidButton.click();
    await expect(reconcile).toHaveCount(0);
    const response = await request.get(`/api/manager/programming/starts/${held}`);
    expect(response.ok()).toBeTruthy();
    expect((await response.json()).reconciliation).toMatchObject({
      start_id: held, kind: "batch", state: "NOT_ACCEPTED",
      reason: "START_VOIDED_BEFORE_ADMISSION", run: null, batch: null,
    });
    expect(traffic.batches).toEqual([]);
    await expect(workspace.locator('[data-kpi="production-sites"] b')).toHaveText("0");
    // Begin a new operator selection only after the old Start is proven void.
    await selectMockProductionSet(page, targets, installed ? 8 : 2);
    await expect(workspace.locator('[data-kpi="production-sites"] b')).toHaveText(String(expectedUnits.length));
  }
  const start = workspace.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled({ timeout: 30_000 });
  expect(traffic.batches).toEqual([]);
  await confirmProgrammingStart(start);
  await expect.poll(() => traffic.batches.map(batch => batch.batchId), { timeout: 30_000 })
    .toEqual([expect.stringMatching(/^[a-f0-9]{32}$/)]);
  const [{ batchId, body }] = traffic.batches;
  if (installed) {
    // The operator cannot stop the Mock under a Batch or an unconfirmed result.
    const refused = await request.post("/api/manager/mock-fleet/stop", { data: {} });
    expect(refused.status()).toBe(409);
    expect((await refused.json()).error.code).toMatch(/^mock_fleet_(busy|open_work)$/);
  }
  expect(body.targets).toEqual(targets);
  expect(body.operations).toEqual(operations);
  expect(body.retry_limit).toBe(0);
  const describeBatch = (view: BatchView) => {
    const diagnosis = view as BatchView & { state?: string; reason?: string; journal_persisted?: boolean };
    const units = view.units as Array<BatchUnit & {
      status?: string; outcome?: string; reason?: string; failure_domain?: string;
    }>;
    const code = (value: string | null | undefined) =>
      value && /^[a-z0-9_.:-]{1,120}$/i.test(value) ? value : null;
    return JSON.stringify({
      batch_id: batchId, state: code(diagnosis.state), outcome: code(view.outcome),
      reason: code(diagnosis.reason), journal_persisted: diagnosis.journal_persisted,
      activation: Object.fromEntries(Object.entries(view.resource_activation ?? {}).map(([alias, value]) => [alias, {
        result: code(value.result), reason: code(value.reason),
        steps: value.steps.map(step => ({ step: code(step.step), result: code(step.result) })),
      }])),
      units: units.map(unit => ({
        ppu_alias: unit.ppu_alias, site_id: unit.site_id, status: code(unit.status),
        outcome: code(unit.outcome), reason: code(unit.reason), failure_domain: code(unit.failure_domain),
        attempts: unit.attempts.map(attempt => ({ attempt: attempt.attempt, outcome: code(attempt.outcome),
          run_id: code(attempt.run_id), job_id: code(attempt.job_id) })),
      })),
    });
  };
  // The Batch activation view is published after activation returns, so an
  // empty activation object does not identify the stage of a stalled B3.
  // Observe only the existing authenticated status API and allowlisted codes;
  // never log credentials, signed requests, arbitrary error text or receipts.
  const observeBootstrap = async (alias: string) => {
    const code = (value: unknown) =>
      typeof value === "string" && /^[a-z0-9_.:-]{1,120}$/i.test(value) ? value : null;
    try {
      const response = await request.get(
        `/api/manager/registry/${encodeURIComponent(alias)}/bootstrap`, { timeout: 5_000 });
      if (!response.ok()) {
        console.error("Installed Mock Bootstrap diagnostic HTTP:", response.status());
        return;
      }
      const view = await response.json() as {
        pairing?: { device_authenticated?: boolean; authentication?: string };
        bootstrap?: {
          deployment?: { state?: string; transaction_id?: string; error_code?: string };
          operation?: { operation_state?: string };
          runtime_deployment?: { state?: string; source?: string };
        };
      };
      console.error("Installed Mock Bootstrap diagnostic:", JSON.stringify({
        batch_id: batchId, ppu_alias: alias,
        authenticated: view.pairing?.device_authenticated === true,
        authentication: code(view.pairing?.authentication),
        deployment_state: code(view.bootstrap?.deployment?.state),
        transaction_id: code(view.bootstrap?.deployment?.transaction_id),
        error_code: code(view.bootstrap?.deployment?.error_code),
        operation_state: code(view.bootstrap?.operation?.operation_state),
        runtime_deployment_state: code(view.bootstrap?.runtime_deployment?.state),
        runtime_deployment_source: code(view.bootstrap?.runtime_deployment?.source),
      }));
    } catch {
      console.error("Installed Mock Bootstrap diagnostic unavailable");
    }
  };
  // Eight sequential PPU asset admissions and 64 Site receipts require a
  // separately bounded large-fleet deadline, not a retry of a failed Batch.
  const diagnoseFleet = () => Promise.all(targets.map(target => observeBootstrap(target.ppu_alias)));
  const batch = await settledManagerBatch(request, batchId!, installed ? 300_000 : 90_000).catch(async error => {
    // A live Batch that never settles also needs evidence. Read only; never retry it.
    const current = await managerBatch(request, batchId!).catch(() => null);
    if (current) console.error("Installed Mock Batch at deadline:", describeBatch(current));
    await diagnoseFleet();
    throw error;
  });
  if (batch.outcome !== "PASS") await diagnoseFleet();
  expect(batch.outcome, describeBatch(batch)).toBe("PASS");
  expect(batch.units.map(({ ppu_alias, site_id }) => ({ ppu_alias, site_id }))).toEqual(expectedUnits);
  for (const unit of batch.units) expect(unit.attempts).toHaveLength(1);
  const runs = await batchRuns(request, batch);
  expect(runs).toHaveLength(expectedUnits.length);
  expect(new Set(runs.map(({ attempt }) => attempt.job_id)).size).toBe(expectedUnits.length);
  expect(new Set(runs.map(({ run }) => run.run_id)).size).toBe(expectedUnits.length);
  for (const { unit, attempt, run } of runs) {
    expect(run).toMatchObject({
      run_id: attempt.run_id, site_id: unit.site_id, outcome: "PASS",
      receipt: { operations, observed_operations: operations, safe_off: true },
    });
    expect(attempt.job_id).toBeTruthy();
    await expect(mockSite(workspace, unit.ppu_alias, unit.site_id)).toHaveAttribute("data-site-state", "success");
  }
  expect(traffic.batches).toHaveLength(1);
  expect(traffic.legacy).toEqual([]);

  const records = await durableRecords(request);
  const terminal = records.findLast(({ event, data }) =>
    event === "BATCH.FINISHED" && data.entity === "batch" && data.key === batchId
    && data.close === true && data.set?.outcome === "PASS");
  expect(terminal, "durable terminal Batch event").toBeDefined();
  const jobs = runs.map(({ unit, attempt, run }) => {
    const record = records.findLast(({ event, data }) =>
      event === "RUN.EVIDENCE" && data.entity === "run" && data.key === run.run_id
      && data.evidence?.run_id === run.run_id && data.evidence.job_id === attempt.job_id
      && data.evidence.ppu_alias === unit.ppu_alias && data.evidence.site_id === unit.site_id
      && data.evidence.outcome === "PASS");
    const digest = record?.data.evidence_sha256;
    expect(digest, "durable Run evidence digest").toMatch(/^[a-f0-9]{64}$/);
    expect(digest).toBe(run.receipt?.controller_debug_sha256);
    expect(record!.seq).toBeLessThan(terminal!.seq);
    return { run_id: run.run_id, job_id: attempt.job_id, ppu_alias: unit.ppu_alias,
      site_id: unit.site_id, evidence_seq: record!.seq, evidence_sha256: digest, safe_off: true };
  });
  const evidence = {
    batch_id: batchId, operations, outcome: batch.outcome, batch_seq: terminal!.seq, jobs,
  };
  await info.attach("installed-mock-batch", {
    body: JSON.stringify(evidence, null, 2), contentType: "application/json",
  });
  console.log("Installed Control Station Mock Batch:", JSON.stringify(evidence));
});
