import { expect, test, type APIRequestContext } from "@playwright/test";
import {
  batchRuns, managed, managerBatch, mockSite, observeManagedTraffic, selectMockProductionSites,
  settledManagerBatch, type BatchUnit, type BatchView,
} from "./mock-cd-managed-helpers";
import { confirmProgrammingStart } from "./programming-job-test-helpers";

const logs = "/api/manager/programming/production-log/files";

type DurableEntry = {
  kind: string;
  key: string;
  seq: number;
  set?: { outcome?: string };
  data?: { outcome?: string; run_id?: string; job_id?: string; record_id?: string };
};

async function durableRecords(request: APIRequestContext): Promise<DurableEntry[]> {
  const listing = await request.get(logs);
  expect(listing.ok(), "Manager can list its durable Production Log").toBeTruthy();
  const { files } = await listing.json() as { files: { name: string }[] };
  const records: DurableEntry[] = [];
  for (const { name } of files) {
    const response = await request.get(`${logs}/${encodeURIComponent(name)}?limit=8388608`);
    expect(response.ok(), `read durable log ${name}`).toBeTruthy();
    const { data, eof } = await response.json() as { data: string; eof: boolean };
    // This acceptance runs against a clean installation, not an operator's history.
    expect(eof, `clean acceptance log ${name} fits in one chunk`).toBe(true);
    records.push(...data.split("\n").filter(Boolean).map(line => JSON.parse(line) as DurableEntry));
  }
  return records;
}

test("Control Station executes a real managed Mock Site Batch and writes durable evidence", async ({ page, request }, info) => {
  test.setTimeout(180_000);
  // The installer run requires precisely one PPU; the existing Linux browser
  // acceptance can use the same assertion against one Site in its real fleet.
  const installedAlias = process.env.PLASMA_INSTALLED_MOCK_PPU;
  const alias = installedAlias ?? managed.ppuA;
  const traffic = observeManagedTraffic(page); // observe the installed BFF, never intercept it
  await page.addInitScript(() => localStorage.setItem("plasma-locale", "en-US"));
  const workspace = await selectMockProductionSites(page, alias, [1], installedAlias ? 1 : 2);
  await expect(workspace.locator(".productionTreePpu").filter({ hasText: alias })).toContainText("MOCK ·");
  await expect(workspace.getByText("MOCK RESULT · Simulation only")).toBeVisible();
  await expect.poll(async () => {
    const response = await request.get(`/api/manager/registry/${encodeURIComponent(alias)}/bootstrap`);
    if (!response.ok()) return null;
    return (await response.json()).pairing;
  }, { timeout: 30_000 }).toMatchObject({ paired: true, device_authenticated: true, ppu_class: "mock" });
  const operations = ["erase", "program", "verify"];
  const start = workspace.getByRole("button", { name: /START PROGRAMMING/ });
  await expect(start).toBeEnabled({ timeout: 30_000 });
  expect(traffic.batches).toEqual([]);
  await confirmProgrammingStart(start);
  await expect.poll(() => traffic.batches.map(batch => batch.batchId), { timeout: 30_000 })
    .toEqual([expect.stringMatching(/^[a-f0-9]{32}$/)]);
  const [{ batchId, body }] = traffic.batches;
  expect(body.targets).toEqual([{ ppu_alias: alias, site_ids: [1] }]);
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
  const observeBootstrap = async () => {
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
        batch_id: batchId,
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
  const batch = await settledManagerBatch(request, batchId!, 90_000).catch(async error => {
    // A live Batch that never settles also needs evidence. Read only; never retry it.
    const current = await managerBatch(request, batchId!).catch(() => null);
    if (current) console.error("Installed Mock Batch at deadline:", describeBatch(current));
    await observeBootstrap();
    throw error;
  });
  if (batch.outcome !== "PASS") await observeBootstrap();
  expect(batch.outcome, describeBatch(batch)).toBe("PASS");
  expect(batch.units).toHaveLength(1);
  expect(batch.units[0]).toMatchObject({ ppu_alias: alias, site_id: 1 });
  const runs = await batchRuns(request, batch);
  expect(runs).toHaveLength(1);
  const [{ attempt, run }] = runs;
  expect(run).toMatchObject({
    run_id: attempt.run_id, site_id: 1, outcome: "PASS",
    receipt: { operations, observed_operations: operations },
  });
  expect(attempt.job_id).toBeTruthy();
  await expect(mockSite(workspace, alias, 1)).toHaveAttribute("data-site-state", "success");
  expect(traffic.batches).toHaveLength(1);
  expect(traffic.legacy).toEqual([]);

  const records = await durableRecords(request);
  const terminal = records.findLast(record =>
    record.kind === "batch" && record.key === batchId && (record.set ?? record.data)?.outcome === "PASS");
  const transaction = records.findLast(record =>
    record.kind === "transaction" && record.key === run.run_id &&
    record.data?.job_id === attempt.job_id && record.data?.outcome === "PASS");
  expect(terminal, "durable terminal Batch record").toBeDefined();
  expect(transaction?.data?.record_id, "durable Job transaction digest").toMatch(/^[a-f0-9]{64}$/);
  const evidence = {
    batch_id: batchId, run_id: run.run_id, job_id: attempt.job_id, ppu_alias: alias,
    site_id: 1, operations, outcome: batch.outcome, batch_seq: terminal!.seq,
    transaction_seq: transaction!.seq, record_id: transaction!.data!.record_id,
  };
  await info.attach("installed-mock-batch", {
    body: JSON.stringify(evidence, null, 2), contentType: "application/json",
  });
  console.log("Installed Control Station Mock Batch:", JSON.stringify(evidence));
});
