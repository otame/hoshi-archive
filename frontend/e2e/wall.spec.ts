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

test("筛选浮层无查看结果按钮，点击外部自动收起；未满页和首次翻页时页码位置不跳动", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  const data = Array.from({ length: 60 }, (_, i) => ({
    subject_id: 2000 + i,
    title: `稳定翻页测试 ${i + 1}`,
    type: "TV",
    date: "2025-01-12",
    score: 7.2,
    votes: 100,
  }));
  await page.route("**/api/discovery?**", async (route) => {
    const q = new URL(route.request().url()).searchParams;
    const size = Number(q.get("limit")) || 24;
    const current = Number(q.get("page")) || 1;
    // 模拟首次翻到第二页时的网络延迟，验证页码栏不会因骨架屏闪烁或高度变化而抖动。
    if (current === 2) await new Promise((r) => setTimeout(r, 180));
    await route.fulfill({
      json: {
        items: data.slice((current - 1) * size, current * size),
        total: data.length,
        page: current,
        total_pages: Math.ceil(data.length / size),
        complete: true,
        status: "ready",
      },
    });
  });
  await page.goto("/#/wall");
  await expect(page.locator(".wall-posters .poster")).toHaveCount(24);
  // 等待入场动画结束再测基准位置。
  await page.waitForTimeout(650);
  const nav = page.getByRole("navigation", { name: "海报墙分页" });
  const boxPage1 = (await nav.boundingBox())!;

  // 首次点击第二页：加载期间与加载完成后页码位置都应保持稳定。
  await nav.getByRole("button", { name: "第 2 页", exact: true }).click();
  await page.waitForTimeout(40);
  const boxLoading = (await nav.boundingBox())!;
  expect(Math.abs(boxLoading.y - boxPage1.y)).toBeLessThanOrEqual(1);
  expect(Math.abs(boxLoading.x - boxPage1.x)).toBeLessThanOrEqual(1);
  await expect(page.locator(".wall-posters .poster").first()).toHaveAttribute(
    "title",
    "稳定翻页测试 25",
  );
  const boxPage2 = (await nav.boundingBox())!;
  expect(Math.abs(boxPage2.y - boxPage1.y)).toBeLessThanOrEqual(1);

  // 点击未满页（第 3 页仅 12 项）：页码不吸附上去，保持与满页相同位置。
  await nav.getByRole("button", { name: "第 3 页", exact: true }).click();
  await expect(page.locator(".wall-posters .poster")).toHaveCount(12);
  const boxPage3 = (await nav.boundingBox())!;
  expect(Math.abs(boxPage3.y - boxPage1.y)).toBeLessThanOrEqual(1);

  // 筛选面板不再有「查看结果」按钮，点击旁边空白处立即收起。
  const filters = page.locator("#wall-filters");
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(filters).toBeVisible();
  await expect(filters.getByRole("button", { name: /查看结果/ })).toHaveCount(0);
  await page.mouse.click(80, 320);
  await expect(filters).toBeHidden();

  // 窄屏端：点击上方蒙层或关闭按钮即可收起底部抽屉。
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(filters).toBeVisible();
  await page.locator(".wall-veil").click({ position: { x: 195, y: 40 } });
  await expect(filters).toBeHidden();
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(filters).toBeVisible();
  await filters.getByRole("button", { name: "收起筛选" }).click();
  await expect(filters).toBeHidden();
  await page.unrouteAll({ behavior: "ignoreErrors" });
});
