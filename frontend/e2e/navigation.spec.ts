import { expect, test } from "@playwright/test";

test("主导航在左侧，设置分类横排，窄屏保留可操作的导航", async ({ page }) => {
  await page.goto("/#/wall");
  const sidebar = page.getByRole("complementary", { name: "应用导航" });
  const main = page.locator("#main-content");
  await expect(
    sidebar.getByRole("link", { name: "首页", exact: true }),
  ).toHaveAttribute("aria-current", "page");
  const left = await sidebar.boundingBox();
  const content = await main.boundingBox();
  expect(left!.x + left!.width).toBeLessThanOrEqual(content!.x + 1);
  await expect(page.getByText("在线模式", { exact: true })).toHaveCount(0);
  await sidebar.getByRole("link", { name: "设置", exact: true }).click();
  const tabs = page
    .getByRole("navigation", { name: "设置分类" })
    .getByRole("button");
  const a = await tabs.nth(0).boundingBox();
  const b = await tabs.nth(1).boundingBox();
  expect(Math.abs(a!.y - b!.y)).toBeLessThan(2);
  expect(b!.x).toBeGreaterThan(a!.x);
  await expect(page.getByText("已启用真实服务", { exact: true })).toHaveCount(
    0,
  );
  await expect(tabs.filter({ hasText: "关于" })).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(
    sidebar.getByRole("link", { name: "搜索作品", exact: true }),
  ).toHaveCount(0);
  await sidebar.getByRole("link", { name: "首页", exact: true }).click();
  await expect(page.getByRole("searchbox", { name: "搜索作品" })).toBeVisible();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(391);
});
