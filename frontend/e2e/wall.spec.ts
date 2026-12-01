import { test, expect } from "@playwright/test";

test("同一行海报、标题区和评分对齐，切回年份复用已读页面", async ({ page }) => {
  const requests: string[] = [];
  await page.route("**/api/discovery?**", async (route) => {
    requests.push(route.request().url());
    const response = await route.fetch();
    const data = await response.json();
    if (data.items.length > 2)
      data.items[1].title =
        "特别长的动画标题测试，跨多行仍须保持同一行封面、日期和评分完全对齐";
    await route.fulfill({ response, json: data });
  });
  await page.goto("/#/wall");
  // 桌面版筛选平时收起，海报占满整行；点「筛选条件」后从右上角弹出。
  const filters = page.locator("#wall-filters");
  await expect(filters).toBeHidden();
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(filters).toBeVisible();
  await expect(page.getByLabel("地区", { exact: true })).toHaveValue("JP");
  await page.getByLabel("年份", { exact: true }).selectOption("2026");
  await page.getByRole("button", { name: "秋季", exact: true }).click();
  await expect(page.getByLabel("TV", { exact: true })).toBeChecked();
  await expect(page.getByLabel("WEB", { exact: true })).not.toBeChecked();
  await expect(page.locator(".poster")).toHaveCount(4);
  const geometry = await page.evaluate(() => {
    const cards = [...document.querySelectorAll(".poster")];
    const panel = document.querySelector("#wall-filters")!.getBoundingClientRect();
    return {
      filtersRight: panel.right,
      catalogRight: document.querySelector(".wall-catalog")!.getBoundingClientRect()
        .right,
      rows: cards
        .slice(0, 2)
        .map((c) =>
          [".posterart", "h3", ".meta", ".rating"].map(
            (s) => c.querySelector(s)!.getBoundingClientRect().top,
          ),
        ),
    };
  });
  // 弹出的筛选面板贴着内容区右边缘，不再占用一栏。
  expect(Math.abs(geometry.filtersRight - geometry.catalogRight)).toBeLessThanOrEqual(1);
  // Chrome lays out in 1/64 px steps, so aligned rows may differ by one step.
  geometry.rows[0].forEach((top, i) =>
    expect(Math.abs(top - geometry.rows[1][i])).toBeLessThanOrEqual(1 / 64),
  );
  await page.getByLabel("WEB", { exact: true }).check();
  await page.getByLabel("地区", { exact: true }).selectOption("CN");
  await expect(page.locator(".poster h3")).toHaveText(["南海风帆"]);
  await page.getByLabel("年份", { exact: true }).selectOption("2025");
  await expect(page.getByText("当前筛选范围内没有作品。")).toBeVisible();
  const previous = requests.length;
  await page.getByLabel("年份", { exact: true }).selectOption("2026");
  await expect(page.locator(".poster h3")).toHaveText(["南海风帆"]);
  expect(requests.length).toBe(previous);
  await expect(
    page.getByRole("button", { name: "秋季", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
});

test("窄屏可展开地区筛选", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/wall");
  await expect(page.getByRole("heading", { name: "新番海报墙" })).toBeVisible();
  await expect(page.getByLabel("地区", { exact: true })).toBeHidden();
  await page.getByRole("button", { name: "筛选条件" }).click();
  await expect(page.getByLabel("地区", { exact: true })).toHaveValue("JP");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBeTruthy();
});

test("旧默认值改为 TV，显式多选可保留；可直达任意页", async ({ page }) => {
  await page.addInitScript(() =>
    sessionStorage.setItem(
      "wall-filter",
      JSON.stringify({ year: 2026, months: "10,11,12", types: "TV,WEB" }),
    ),
  );
  await page.route("**/api/discovery?**", async (route) => {
    const url = new URL(route.request().url());
    url.searchParams.set("limit", "1");
    await route.fulfill({ response: await route.fetch({ url: url.href }) });
  });
  await page.goto("/#/wall");
  const nav = page.getByRole("navigation", { name: "海报墙分页" });
  await expect(nav).toContainText("第 1 / 4 页");
  const marginDifference = await nav.evaluate((el) => {
    const box = el.getBoundingClientRect();
    const first = el.firstElementChild!.getBoundingClientRect();
    const last = el.lastElementChild!.getBoundingClientRect();
    return Math.abs((first.left - box.left) - (box.right - last.right));
  });
  expect(marginDifference).toBeLessThan(2);
  await nav.getByRole("button", { name: "第 3 页", exact: true }).click();
  await expect(nav).toContainText("第 3 / 4 页");
  await expect(page.locator(".poster h3")).toHaveText(["轨道来信"]);
  await nav.getByLabel("跳转页码").fill("4");
  await nav.getByRole("button", { name: "跳转", exact: true }).click();
  await expect(page.locator(".poster h3")).toHaveText(["星路观察局"]);
  await nav.getByRole("button", { name: "第一页", exact: true }).click();
  await expect(nav).toContainText("第 1 / 4 页");
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await page.getByLabel("WEB", { exact: true }).check();
  await expect(nav).toContainText("第 1 / 6 页");
  await page.reload();
  await expect(page.getByLabel("WEB", { exact: true })).toBeChecked();
  await page.unrouteAll({ behavior: "ignoreErrors" });
});
