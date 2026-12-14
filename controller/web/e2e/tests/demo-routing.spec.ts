import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";

const productLinks = [
  ["入口", "/demo"],
  ["量產模式", "/fleet"],
  ["工程模式", "/engineering"],
] as const;

async function expectProductNavigation(page: Page, activeLabel: string) {
  const nav = page.getByRole("navigation", { name: "產品模式" });
  await expect(nav).toBeVisible();

  for (const [label, href] of productLinks) {
    const link = nav.getByRole("link", { name: label, exact: true });
    await expect(link).toHaveAttribute("href", href);
    if (label === activeLabel) {
      await expect(link).toHaveAttribute("aria-current", "page");
    } else {
      await expect(link).not.toHaveAttribute("aria-current", "page");
    }
  }

  return nav;
}

test("demo entry exposes only canonical Product Modes in top-level navigation", async ({ page }) => {
  await page.goto("/demo");
  await expectProductNavigation(page, "入口");

  await expect(page.getByRole("heading", { name: "選擇產品模式" })).toBeVisible();
  const production = page.locator('a.demoCard[href="/fleet"]');
  const engineering = page.locator('a.demoCard[href="/engineering"]');
  await expect(production).toHaveAttribute("href", "/fleet");
  await expect(engineering).toHaveAttribute("href", "/engineering");
  const entryCards = page.locator("a.demoCard");
  await expect(entryCards).toHaveCount(6);
  const expectedRoutes = ["/fleet", "/engineering", "/devices", "/documents", "/ic-management", "/fleet/mock"];
  for (const [index, route] of expectedRoutes.entries()) {
    await expect(entryCards.nth(index)).toHaveAttribute("href", route);
    await expect(entryCards.nth(index).locator(".demoCardHead span")).toHaveText(String(index + 1).padStart(2, "0"));
  }
  await expect(entryCards.last().getByRole("heading", { name: "PMode Mock", exact: true })).toBeVisible();
  await expect(page.locator(".demoCard dl"), "Mode cards must not expose obsolete implementation metadata").toHaveCount(0);
  await expect(production.getByText("production", { exact: true })).toHaveCount(0);
  await expect(engineering.getByText("engineering", { exact: true })).toHaveCount(0);
  await expect(production.getByText("唯讀聚合", { exact: true })).toHaveCount(0);
  await expect(engineering.getByText("工程能力", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("navigation", { name: "產品模式" }).getByRole("link", { name: /Fleet/ })).toHaveCount(0);
  await expect(page.getByRole("navigation", { name: "產品模式" }).getByRole("link", { name: /單機 PPU/ })).toHaveCount(0);

  await production.click();
  await expect(page).toHaveURL(/\/fleet$/);
  await expect(page.getByRole("heading", { name: "PMODE · FACTORY CONSOLE" })).toBeVisible();
  await expectProductNavigation(page, "量產模式");

  // Standard browser CI intentionally does not start the Python Gateway.
  // A no-response transport failure must be reported as Gateway unreachable
  // with unknown PPU state, not as a provider failure or the retired Fleet BFF.
  await expect(page.getByLabel("Factory communication health")).toContainText("Gateway UNREACHABLE · PPU UNKNOWN");
  await expect(page.getByRole("status")).toContainText("Plasma Web REST Gateway 無法連線。");
  await expect(page.getByText("Fleet BFF HTTP 503")).toHaveCount(0);

  await page.getByRole("navigation", { name: "產品模式" }).getByRole("link", { name: "工程模式", exact: true }).click();
  await expect(page).toHaveURL(/\/engineering$/);
  await expect(page.getByRole("heading", { name: "Engineering Mode" })).toBeVisible();
  await expectProductNavigation(page, "工程模式");

  await page.getByRole("navigation", { name: "產品模式" }).getByRole("link", { name: "入口", exact: true }).click();
  await expect(page).toHaveURL(/\/demo$/);
  await expect(page.getByRole("heading", { name: "選擇產品模式" })).toBeVisible();
  await expectProductNavigation(page, "入口");
});

test("language switching becomes interactive after hydration and then updates immediately", async ({ page }) => {
  await page.goto("/fleet");
  await expect(page.getByRole("navigation", { name: "產品模式" })).toBeVisible();

  const english = page.getByRole("button", { name: "EN", exact: true });
  await expect(english, "locale control must not accept a click before hydration is interactive").toBeEnabled();
  await english.click();
  await expect(page.getByRole("navigation", { name: "Product mode" }), "locale change should not wait on polling/storage propagation after the control is enabled").toBeVisible({ timeout: 300 });
  await expect(page.getByRole("link", { name: "Production Mode", exact: true })).toBeVisible({ timeout: 300 });
  await expect(page.locator("html")).toHaveAttribute("lang", "en-US", { timeout: 300 });

  const traditionalChinese = page.getByRole("button", { name: "繁中", exact: true });
  await expect(traditionalChinese).toBeEnabled();
  await traditionalChinese.click();
  await expect(page.getByRole("navigation", { name: "產品模式" })).toBeVisible({ timeout: 300 });
  await expect(page.locator("html")).toHaveAttribute("lang", "zh-TW", { timeout: 300 });
});


test("demo landing content follows locale switching", async ({ page }) => {
  await page.goto("/demo");
  await expect(page.getByRole("heading", { name: "選擇產品模式" })).toBeVisible();
  await expect(page.getByText("架構邊界", { exact: true })).toBeVisible();
  await expect(page.getByText("開啟量產模式 →", { exact: true })).toBeVisible();
  await expect(page.locator(".demoCard dl")).toHaveCount(0);

  await page.getByRole("button", { name: "EN", exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("lang", "en-US", { timeout: 300 });
  await expect(page.getByRole("heading", { name: "Choose Product Mode" })).toBeVisible({ timeout: 300 });
  await expect(page.getByText("Architecture boundary", { exact: true })).toBeVisible({ timeout: 300 });
  await expect(page.getByText("Open Production Mode →", { exact: true })).toBeVisible({ timeout: 300 });
  await expect(page.getByText("Open Engineering Mode →", { exact: true })).toBeVisible({ timeout: 300 });
  await expect(page.getByText("Read-only aggregation", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Engineering capability", { exact: true })).toHaveCount(0);

  await page.getByRole("button", { name: "繁中", exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("lang", "zh-TW", { timeout: 300 });
  await expect(page.getByRole("heading", { name: "選擇產品模式" })).toBeVisible({ timeout: 300 });
});

test("technology overview is bilingual and keeps the existing product entry", async ({ page }) => {
  await page.goto("/demo");
  const overview = page.getByRole("region", { name: "PLASMA", exact: true });
  await expect(overview).toBeVisible();
  await expect(overview.getByRole("heading", { name: "OPP", exact: true })).toBeVisible();
  await expect(overview.getByRole("heading", { name: "OPF", exact: true })).toBeVisible();
  await expect(overview.getByRole("heading", { name: "工程成果與驗證邊界" })).toBeVisible();
  await expect(overview.getByRole("link", { name: "直接前往產品操作 ↓" })).toHaveAttribute("href", "#product-modes");
  await expect(page.locator("a.demoCard")).toHaveCount(6);
  await expect(page.locator("a.demoCard").last()).toHaveAttribute("href", "/fleet/mock");
  await page.getByRole("button", { name: "EN", exact: true }).click();
  await expect(overview.getByRole("heading", { name: "Engineering evidence and qualification" })).toBeVisible();
  await expect(overview.getByRole("heading", { name: "System architecture" })).toBeVisible();
});

test("V2.1 video is opt-in, responsive, and uses only the approved video", async ({ page }) => {
  const embed = "https://www.youtube-nocookie.com/embed/SRXUREXNMAI?autoplay=1";
  await page.route("https://www.youtube-nocookie.com/**", route =>
    route.fulfill({ status: 200, contentType: "text/html", body: "<html><body>Local test fixture</body></html>" })
  );
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/demo");
  const panel = page.locator(".demoVideoPanel");
  await expect(panel.getByRole("heading", { name: "PLASMA Technology Overview V2.1" })).toBeVisible();
  await expect(panel.locator("iframe")).toHaveCount(0);
  await expect(panel.getByRole("link", { name: "在 YouTube 觀看 V2.1 ↗" })).toHaveAttribute("href", "https://youtu.be/SRXUREXNMAI");
  await expect(page.locator('a[href*="AcAnuNKzspY"], iframe[src*="AcAnuNKzspY"]')).toHaveCount(0);
  await expect(panel.getByRole("button", { name: "播放技術介紹影片" })).toBeVisible();
  const box = await panel.locator(".demoVideoFrame").boundingBox();
  expect(box).not.toBeNull();
  expect(box!.width).toBeLessThanOrEqual(390);
  expect(Math.abs(box!.width / box!.height - 16 / 9)).toBeLessThan(0.05);
  await panel.getByRole("button", { name: "播放技術介紹影片" }).click();
  await expect(panel.locator("iframe")).toHaveAttribute("src", embed);
  await expect(page.locator("a.demoCard")).toHaveCount(6);
});
