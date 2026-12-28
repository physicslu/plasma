import { expect, test } from "@playwright/test";

async function settingsVisualContract(page: import("@playwright/test").Page) {
  return await page.evaluate(() => {
    function style(selector: string) {
      const element = document.querySelector(selector);
      if (!(element instanceof HTMLElement)) throw new Error(`Missing ${selector}`);
      const computed = window.getComputedStyle(element);
      return {
        borderRadius: computed.borderRadius,
        padding: computed.padding,
        backgroundColor: computed.backgroundColor,
        fontSize: computed.fontSize,
        fontWeight: computed.fontWeight,
        lineHeight: computed.lineHeight,
      };
    }
    function height(selector: string) {
      const element = document.querySelector(selector);
      if (!(element instanceof HTMLElement)) throw new Error(`Missing ${selector}`);
      return element.getBoundingClientRect().height;
    }
    return {
      card: style(".settingsCard"),
      guide: style(".settingsGuide"),
      primaryAction: style('.settingsActions button[data-variant="primary"]'),
      field: style(".settingsField input, .settingsField select"),
      fieldHeight: height(".settingsField input, .settingsField select"),
      primaryActionHeight: height('.settingsActions button[data-variant="primary"]'),
    };
  });
}

test("Mock Demo Settings keep the shared Settings visual contract and stay out of EMode navigation", async ({ page }) => {
  const mockSettings = {
    profile_id: "default",
    revision: 2,
    enabled: true,
    default_image_size_bytes: 1024 * 1024,
    seed: { mode: "auto", fixed_seed: null },
    operations: {
      erase: { error_rate_per_mille: 1, base_time_ms: 1000, throughput_bytes_per_second: 2048 * 1024, jitter_ms: 200 },
      program: { error_rate_per_mille: 50, base_time_ms: 500, throughput_bytes_per_second: 512 * 1024, jitter_ms: 200 },
      verify: { error_rate_per_mille: 20, base_time_ms: 300, throughput_bytes_per_second: 1024 * 1024, jitter_ms: 100 },
      read: { error_rate_per_mille: 5, base_time_ms: 200, throughput_bytes_per_second: 1024 * 1024, jitter_ms: 100 },
    },
  };

  await page.route("**/api/mock/runtime?scope=mock-fleet", route => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ ok: true, mock_runtime: mockSettings }),
  }));

  await page.goto("/engineering");
  await expect(page.locator(".engineeringSidebar").getByRole("button", { name: /Mock Runtime/ })).toHaveCount(0);
  await page.goto("/fleet/mock");
  await expect(page.getByRole("region", { name: "Mock Settings Guide" })).toBeVisible();
  const mockVisual = await settingsVisualContract(page);
  const mockPage = await page.locator(".settingsPage").boundingBox();

  expect(mockVisual.fieldHeight).toBe(36);
  expect(mockVisual.primaryActionHeight).toBe(38);
  expect(mockVisual.card.borderRadius).toBe("10px");
  expect(mockVisual.field.borderRadius).toBe("6px");
  expect(mockVisual.primaryAction.borderRadius).toBe("6px");
  expect(mockPage).not.toBeNull();
  expect(mockPage!.height).toBeGreaterThan(0);
});
