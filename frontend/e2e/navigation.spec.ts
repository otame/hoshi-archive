import { expect, test } from "@playwright/test";

test("主导航在顶栏，设置分类竖排，窄屏保留可操作的导航", async ({ page }) => {
  await page.goto("/#/wall");
  const sidebar = page.getByRole("complementary", { name: "应用导航" });
  const main = page.locator("#main-content");
  await expect(
    sidebar.getByRole("link", { name: "首页", exact: true }),
  ).toHaveAttribute("aria-current", "page");
  const tabs0 = await sidebar
    .getByRole("navigation", { name: "主导航" })
    .boundingBox();
  // 主导航是一排居中的标签，浮在页面标题上方。
  const title = await main
    .getByRole("button", { name: "上一季" })
    .boundingBox();
  expect(tabs0!.y + tabs0!.height).toBeLessThanOrEqual(title!.y);
  expect(
    Math.abs(tabs0!.x + tabs0!.width / 2 - (page.viewportSize()!.width / 2)),
  ).toBeLessThan(2);
  await expect(page.getByText("在线模式", { exact: true })).toHaveCount(0);
  await sidebar.getByRole("link", { name: "设置", exact: true }).click();
  const tabs = page
    .getByRole("navigation", { name: "设置分类" })
    .getByRole("button");
  const a = await tabs.nth(0).boundingBox();
  const b = await tabs.nth(1).boundingBox();
  // 设置分类在表单左侧竖排。
  expect(Math.abs(a!.x - b!.x)).toBeLessThan(2);
  expect(b!.y).toBeGreaterThan(a!.y);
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
