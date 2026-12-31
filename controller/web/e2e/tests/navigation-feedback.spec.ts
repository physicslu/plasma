import { expect, test, type Page, type Route } from "@playwright/test";

// #1526: a slow or silent Manager or connection must be told, never guessed as
// a failure, and nothing may be asked again without the operator.

const feedback = (page: Page) => page.locator(".navigationFeedback");
const card = (page: Page, path: string) => page.locator(`a.demoCard[href="${path}"]`);

/** Holds the page data of one path until ``open``. Set before the entry page
 * opens, because the router reads visible links ahead. */
async function holdPage(page: Page, path: string) {
  const held: Route[] = [];
  let holding = true;
  await page.route(url => url.pathname === path || url.pathname === `${path}.rsc`, async route => {
    if (holding) held.push(route); else await route.continue();
  });
  return {
    held,
    async open() { holding = false; for (const route of held.splice(0)) await route.continue().catch(() => undefined); },
    async fail() { holding = false; for (const route of held.splice(0)) await route.abort("connectionreset").catch(() => undefined); },
  };
}

async function entry(page: Page, language?: "EN") {
  await page.goto("/demo");
  await expect(page.locator(".globalLocale")).toHaveAttribute("aria-busy", "false");
  if (language) await page.getByRole("button", { name: language, exact: true }).click();
}

test("a fast page shows no message", async ({ page }) => {
  await entry(page);
  await page.evaluate(() => {
    const seen: string[] = [];
    (window as unknown as { seen: string[] }).seen = seen;
    new MutationObserver(() => {
      const text = document.querySelector(".navigationFeedback")?.textContent;
      if (text) seen.push(text);
    }).observe(document.querySelector(".navigationFeedback")!, { childList: true, characterData: true, subtree: true });
  });
  await card(page, "/documents").click();
  await expect(page).toHaveURL(/\/documents$/);
  await page.waitForTimeout(300);
  await expect(feedback(page)).toHaveText("");
});

for (const [language, opening, waiting, reload] of [
  [undefined, "正在開啟…", "仍在等待頁面回應…", "重新載入"],
  ["EN", "Opening…", "Still waiting for the page…", "Reload"],
] as const) {
  test(`a page that does not come is told, and opened again only by hand (${language ?? "繁中"})`, async ({ page }) => {
    await page.clock.install();
    const documents = await holdPage(page, "/documents");
    await entry(page, language);
    await page.clock.pauseAt(Date.now() + 60_000); // from here only runFor moves the time
    await card(page, "/documents").click();
    await expect.poll(() => documents.held.length).toBeGreaterThan(0);
    const asked = documents.held.length;
    await page.clock.runFor(100);
    await expect(feedback(page)).toHaveText("");
    await page.clock.runFor(100);
    await expect(feedback(page).locator('[aria-live="polite"]')).toHaveText(opening);
    await expect(feedback(page).getByRole("button")).toHaveCount(0);
    await page.clock.runFor(9_000);
    await expect(feedback(page).locator('[aria-live="polite"]')).toHaveText(opening);
    await page.clock.runFor(1_000);
    await expect(feedback(page).locator('[aria-live="polite"]')).toHaveText(waiting);
    await expect(feedback(page).getByRole("button", { name: reload, exact: true })).toBeVisible();
    await page.clock.runFor(60_000);
    expect(documents.held.length, "no automatic retry").toBe(asked);
    await expect(page).toHaveURL(/\/demo$/);
    await documents.open();
    // The held answer came: the page opens by itself and the message goes.
    await expect(page).toHaveURL(/\/documents$/);
    await page.clock.runFor(200);
    await expect(feedback(page)).toHaveText("");
  });

  test(`the manual reload opens the wanted page (${language ?? "繁中"})`, async ({ page }) => {
    await page.clock.install();
    let first = true;
    await page.route(url => url.pathname.startsWith("/documents"), async route => {
      if (route.request().isNavigationRequest()) { first = false; await route.continue(); }
      else if (first) return; // the first request never gets an answer
      else await route.continue();
    });
    await entry(page, language);
    await page.clock.pauseAt(Date.now() + 60_000); // from here only runFor moves the time
    await card(page, "/documents").click();
    await page.clock.runFor(10_200);
    await feedback(page).getByRole("button", { name: reload, exact: true }).click();
    await expect(page).toHaveURL(/\/documents$/);
    expect(first).toBe(false);
    await expect(feedback(page)).toHaveText("");
  });
}

test("a page that fails ends the wait instead of waiting for ever", async ({ page }) => {
  const documents = await holdPage(page, "/documents");
  await entry(page);
  await card(page, "/documents").click();
  await expect(feedback(page)).toContainText("正在開啟…");
  await documents.fail();
  await expect(page).toHaveURL(/\/documents$/); // the router opens it as a whole page
  await expect(feedback(page)).toHaveText("");
});

test("another link and Back replace or end the wait", async ({ page }) => {
  await page.goto("/documents");
  const devices = await holdPage(page, "/devices");
  await entry(page);
  await card(page, "/devices").click();
  await expect(feedback(page)).toContainText("正在開啟…");
  await page.getByRole("navigation", { name: "產品模式" }).getByRole("link", { name: "量產模式" }).click();
  await expect(page).toHaveURL(/\/fleet$/);
  await expect(feedback(page)).toHaveText("");
  await devices.open();
  await page.waitForTimeout(300);
  await expect(page).toHaveURL(/\/fleet$/); // the late answer changes nothing
});

test("a new tab, a changed click and another site show nothing here", async ({ page, context }) => {
  await entry(page);
  const link = card(page, "/documents");
  for (const modifiers of [["Control"], ["Shift"]] as Array<Array<"Control" | "Shift">>) {
    const opened = context.waitForEvent("page");
    await link.click({ modifiers });
    await (await opened).close();
  }
  await page.evaluate(() => {
    for (const [href, target, download] of [
      ["https://example.invalid/x", "", ""], ["/documents", "_blank", ""],
      ["/documents", "", "x"], ["#here", "", ""]]) {
      const anchor = document.createElement("a");
      anchor.href = href; anchor.target = target; anchor.textContent = "x";
      if (download) anchor.download = download;
      document.body.append(anchor);
      anchor.addEventListener("click", event => event.preventDefault());
      anchor.click();
      anchor.remove();
    }
  });
  await page.waitForTimeout(400);
  await expect(feedback(page)).toHaveText("");
  await expect(page).toHaveURL(/\/demo(#here)?$/);
});

// ------------------------------------------------------------ IC Selector

const total = (size: number) => ({
  ok: true, scope: "customer_ic_selector", query: "", levels: [1, 2, 3], catalog_size: size, count: 0,
  total_count: 0, limit: 1, offset: 0, results: [], local_results: [],
});

test("IC Selector tells loading, the reason of a failure, and tries again only by hand", async ({ page }) => {
  let asked = 0;
  const held: Route[] = [];
  await page.route(/\/devices\/search|\/device-selector|catalog\/.*search|\/api\/.*levels=/, async route => {
    asked += 1;
    if (asked === 1) { held.push(route); return; }
    if (asked === 2) { await route.fulfill({ status: 502, contentType: "text/html", body: "<html>bad gateway</html>" }); return; }
    await route.fulfill({ json: total(4641) });
  });
  await page.goto("/devices");
  const meta = page.locator(".icSelectorCatalogMeta");
  await expect(meta.getByRole("status")).toHaveText("正在載入總數…");
  await expect(meta.locator("b")).toHaveText("—");
  await expect.poll(() => held.length).toBe(1);
  await held[0].fulfill({ status: 503, json: { ok: false, error: { message: "Catalog is being replaced" } } });
  const alert = page.locator(".icSelector").getByRole("alert");
  await expect(alert).toContainText("無法載入 ICPN 總數：Catalog is being replaced");
  await expect(meta.getByRole("status")).toHaveText("");
  await page.waitForTimeout(500);
  expect(asked, "no automatic retry").toBe(1);
  await alert.getByRole("button", { name: "重試" }).click();
  await expect(alert).toContainText("Device search HTTP 502");
  await alert.getByRole("button", { name: "重試" }).click();
  await expect(meta.locator("b")).toHaveText("4,641");
  await expect(alert).toHaveCount(0);
  expect(asked).toBe(3);
});

test("the total of other levels that comes late is not shown", async ({ page }) => {
  const held: Route[] = [];
  await page.route(/\/api\/.*levels=/, async route => {
    const levels = new URL(route.request().url()).searchParams.get("levels");
    if (levels === "1,2,3") { held.push(route); return; }
    await route.fulfill({ json: total(7) });
  });
  await page.goto("/devices");
  await expect.poll(() => held.length).toBe(1);
  await page.getByRole("button", { name: "L3 Verified", exact: true }).click();
  const size = page.locator(".icSelectorCatalogMeta b");
  await expect(size).toHaveText("7");
  await held[0].fulfill({ json: total(4641) }).catch(() => undefined);
  await page.waitForTimeout(300);
  await expect(size).toHaveText("7");
});

// ------------------------------------------------------------ IC Management

const record = { vendor: "ACME", identifier: "AC-1", family: "AC", package: "SO8", flash_size: "1 KiB" };
const records = (identifier: string) => ({
  local: [{ record: { ...record, identifier }, profile: { profile_id: "p" }, revision: 1 }],
  history: { active_revision: null, revisions: [], audit: [] },
});
const MANAGEMENT = /\/api\/manager\/catalog\/management(\/[a-z-]+)?$/;

test("IC Management tells loading, the reason of a failure, and tries again only by hand", async ({ page }) => {
  const held: Route[] = [];
  let asked = 0;
  await page.route(MANAGEMENT, async route => {
    asked += 1;
    if (asked === 1) held.push(route);
    else if (asked === 2) await route.abort("connectionrefused");
    else await route.fulfill({ json: records("AC-1") });
  });
  await page.goto("/ic-management");
  await expect(page.getByRole("status").filter({ hasText: "正在載入 IC 資料…" })).toBeVisible();
  await expect.poll(() => held.length).toBe(1);
  await held[0].fulfill({ status: 504, contentType: "text/html", body: "<html></html>" });
  const alert = page.locator(".managementError");
  await expect(alert).toContainText("無法載入 IC 資料：Catalog HTTP 504");
  await page.waitForTimeout(500);
  expect(asked, "no automatic retry").toBe(1);
  await alert.getByRole("button", { name: "重試" }).click();
  await expect(alert).toContainText("Failed to fetch");
  await page.getByRole("button", { name: "EN", exact: true }).click();
  await alert.getByRole("button", { name: "Retry" }).click();
  await expect(page.locator(".managementList button").first()).toContainText("AC-1");
  await expect(alert).toHaveCount(0);
  expect(asked).toBe(3);
});

test("a saved record is not sent again when only the reading after it fails", async ({ page }) => {
  const writes: string[] = [];
  let reads = 0;
  await page.route(MANAGEMENT, async route => {
    const request = route.request();
    if (request.method() === "POST") {
      writes.push(new URL(request.url()).pathname.split("/").pop()!);
      await route.fulfill({ json: { ok: true, changes: [{ record, profile: { profile_id: "p" }, change: "new" }] } });
      return;
    }
    reads += 1;
    if (reads === 2) await route.fulfill({ status: 503, json: { error: { message: "Manager is busy" } } });
    else await route.fulfill({ json: records(reads === 1 ? "AC-1" : "AC-2") });
  });
  await page.goto("/ic-management");
  await expect(page.locator(".managementList button").first()).toContainText("AC-1");
  await page.getByRole("button", { name: "Validate", exact: true }).click();
  await page.getByRole("button", { name: "Save local changes" }).click();
  await expect(page.getByText("Local records saved atomically.")).toBeVisible();
  await expect(page.locator(".managementError")).toContainText("Manager is busy");
  await page.locator(".managementError").getByRole("button").click();
  await expect(page.locator(".managementList button").first()).toContainText("AC-2");
  expect(writes).toEqual(["validate", "local"]);
});

test("an older answer never replaces the records read after a write", async ({ page }) => {
  const held: Route[] = [];
  await page.route(MANAGEMENT, async route => {
    if (route.request().method() === "POST")
      await route.fulfill({ json: { ok: true, changes: [{ record, profile: { profile_id: "p" }, change: "new" }] } });
    else if (held.length === 0) held.push(route);
    else await route.fulfill({ json: records("AC-NEW") });
  });
  await page.goto("/ic-management");
  await expect.poll(() => held.length).toBe(1);
  await page.getByRole("button", { name: "Validate", exact: true }).click();
  await page.getByRole("button", { name: "Save local changes" }).click();
  await expect(page.locator(".managementList button").first()).toContainText("AC-NEW");
  await held[0].fulfill({ json: records("AC-OLD") });
  await page.waitForTimeout(300);
  await expect(page.locator(".managementList button").first()).toContainText("AC-NEW");
  await expect(page.getByText("AC-OLD")).toHaveCount(0);
});

test("leaving a page that still loads shows no error on the next one", async ({ page }) => {
  const errors: Error[] = [];
  page.on("pageerror", error => errors.push(error));
  const held: Route[] = [];
  await page.route(MANAGEMENT, async route => { held.push(route); });
  await page.goto("/ic-management");
  await expect.poll(() => held.length).toBe(1);
  await page.getByRole("navigation", { name: "產品模式" }).getByRole("link", { name: "入口" }).click();
  await expect(page).toHaveURL(/\/demo$/);
  await held[0].fulfill({ status: 500, json: {} }).catch(() => undefined);
  await page.waitForTimeout(300);
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(errors).toEqual([]);
});
