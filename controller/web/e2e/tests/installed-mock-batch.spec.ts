import { expect, test, type APIRequestContext } from "@playwright/test";
import {
  batchRuns, managed, mockSite, observeManagedTraffic, selectMockProductionSites, settledManagerBatch,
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
  const batch = await settledManagerBatch(request, batchId!, 90_000);
  const diagnosis = batch as unknown as { reason?: string; units: Array<{
    ppu_alias: string; site_id: number; outcome?: string; reason?: string; failure_domain?: string;
  }> };
  const diagnostic = JSON.stringify({
    batch_id: batchId, outcome: batch.outcome, reason: diagnosis.reason,
    activation: Object.fromEntries(Object.entries(batch.resource_activation ?? {}).map(([alias, value]) => [alias, {
      result: value.result, reason: value.reason,
      steps: value.steps.map(step => ({ step: step.step, result: step.result })),
    }])),
    units: diagnosis.units.map(unit => ({ ppu_alias: unit.ppu_alias, site_id: unit.site_id,
      outcome: unit.outcome, reason: unit.reason, failure_domain: unit.failure_domain })),
  });
  expect(batch.outcome, diagnostic).toBe("PASS");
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
