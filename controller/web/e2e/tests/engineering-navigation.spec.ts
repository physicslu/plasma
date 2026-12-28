import { expect, test, type Page } from "@playwright/test";
import { Z2, mockManager } from "./managed-programming-helpers";

// EMode navigation: Programming, PPU and Diagnostics only. Opening EMode,
// switching a page or choosing a PPU reads; it never starts anything.

const sidebar = (page: Page) => page.locator(".engineeringSidebar nav");
const other = { ...Z2, alias: "z3", ppuId: "z3-hil" };

test("EMode opens on Programming and offers no empty page, Gateway setting or second programming entry", async ({ page }) => {
  await mockManager(page, { ppus: [Z2] });
  await page.goto("/engineering");
  await expect(sidebar(page).locator(":scope > button, :scope > .engineeringNavTreeGroup > button")).toHaveText([
    /Programming/, /PPU/, /Diagnostics/,
  ]);
  await expect(sidebar(page).getByRole("button", { name: "Programming", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator('[data-programming-backend="manager"]')).toBeVisible();
  await sidebar(page).getByRole("button", { name: "PPU", exact: true }).click();
  await sidebar(page).getByRole("button", { name: "Platform", exact: true }).click();
  await expect(page.getByRole("region", { name: "PPU Platform Release", exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: "Bundle Programming" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Start Programming", exact: true })).toHaveCount(0);
  await sidebar(page).getByRole("button", { name: "Registration", exact: true }).click();
  await expect(page.getByRole("button", { name: "Disable Registration" })).toBeVisible();
  await expect(page.getByText("PPU Network Configuration")).toHaveCount(0);
});

test("opening EMode, visiting every page and choosing a PPU starts no Job and no diagnostic", async ({ page }) => {
  const counters = await mockManager(page, { ppus: [Z2, other] });
  const removed: string[] = [];
  page.on("request", request => {
    if (/settings\/gateway|\/network(-commissioning)?$/.test(new URL(request.url()).pathname)) removed.push(request.url());
  });
  await page.goto("/engineering");
  const ppu = page.getByLabel("Engineering PPU", { exact: true });
  await expect(ppu.locator("option")).toHaveCount(2);
  await ppu.selectOption("z3");
  await ppu.selectOption("z2");
  await sidebar(page).getByRole("button", { name: "PPU", exact: true }).click();
  for (const name of ["Platform", "Registration", "Sites", "Overview"]) {
    await sidebar(page).getByRole("button", { name, exact: true }).click();
    await expect(page.getByRole("heading", { name, exact: true, level: 2 })).toBeVisible();
    if (name === "Platform") await page.getByLabel("Known PPU").selectOption("z3");
  }
  await sidebar(page).getByRole("button", { name: "Diagnostics", exact: true }).click();
  await page.getByLabel("目標 PPU").selectOption("z3");
  await expect(page.getByRole("heading", { name: "OpenOCD Control Plane Test", exact: true })).toBeVisible();
  await page.getByLabel("目標 PPU").selectOption("z2");
  await sidebar(page).getByRole("button", { name: "Programming", exact: true }).click();
  await expect(ppu).toBeVisible();
  await page.waitForTimeout(1000);
  expect(counters.mutations.filter(entry => !entry.endsWith("/api/manager/ppu"))).toEqual([]);
  expect(counters.batches).toEqual([]);
  expect(counters.issued).toEqual([]);
  expect(removed).toEqual([]);
});

test("a chosen EMode page other than the default survives a mode switch", async ({ page }) => {
  await mockManager(page, { ppus: [Z2] });
  await page.goto("/engineering");
  await sidebar(page).getByRole("button", { name: "Diagnostics", exact: true }).click();
  await page.getByRole("link", { name: "量產模式", exact: true }).click();
  await expect(page).toHaveURL(/\/fleet$/);
  await page.getByRole("link", { name: "工程模式", exact: true }).click();
  await expect(sidebar(page).getByRole("button", { name: "Diagnostics", exact: true })).toHaveAttribute("aria-pressed", "true");
});
