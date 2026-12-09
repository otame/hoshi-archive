import { expect, test } from "@playwright/test";

const work = { provider: "tmdb", kind: "tv", source_id: "900001" };
const keys = Array.from(
  { length: 12 },
  (_, i) => "S01E" + String(i + 1).padStart(2, "0"),
);

test("海报墙可逐季前后翻，筛选标签可单独移除", async ({ page }) => {
  await page.addInitScript(() =>
    sessionStorage.setItem(
      "wall-v3-filter",
      JSON.stringify({ year: 2026, months: "1,2,3" }),
    ),
  );
  await page.goto("/#/wall");
  // 桌面版的筛选平时收起，从「筛选条件」按钮弹出，点击外部自动收起。
  const toggleFilters = () =>
    page.getByRole("button", { name: /^筛选条件/ }).click();
  await toggleFilters();
  const year = page.getByLabel("年份", { exact: true });
  const picked = (name: string) =>
    expect(
      page.getByRole("button", { name, exact: true }),
    ).toHaveAttribute("aria-pressed", "true");
  await expect(year).toHaveValue("2026");
  await picked("冬季");
  await page.getByRole("button", { name: "上一季" }).click();
  await expect(page.locator("#wall-filters")).toBeHidden();
  await toggleFilters();
  await expect(year).toHaveValue("2025");
  await picked("秋季");
  await page.getByRole("button", { name: "下一季" }).click();
  await toggleFilters();
  await expect(year).toHaveValue("2026");
  await picked("冬季");
  await page.getByRole("button", { name: "全年", exact: true }).click();
  await page.getByRole("button", { name: "上一年" }).click();
  await toggleFilters();
  await expect(year).toHaveValue("2025");
  await picked("全年");
  await page.getByLabel("地区", { exact: true }).selectOption("CN");
  await page.getByRole("button", { name: "移除筛选 中国" }).click();
  await toggleFilters();
  await expect(page.getByLabel("地区", { exact: true })).toHaveValue("JP");
});

test("搜索框在任意页面可用，快捷键聚焦，结果可按类型收窄", async ({ page }) => {
  await page.goto("/#/settings");
  await expect(page.getByRole("heading", { name: "设置" })).toBeVisible();
  await page.keyboard.press("Control+k");
  const box = page.getByRole("searchbox", { name: "搜索作品" });
  await expect(box).toBeFocused();
  await box.fill("星轨档案");
  await box.press("Enter");
  const cards = page.locator(".work-result-card");
  await expect(cards).toHaveCount(3);
  await page
    .getByRole("group", { name: "作品类型" })
    .getByRole("button", { name: "电影" })
    .click();
  await expect(cards).toHaveCount(1);
  // 数据来源在结果页上切换。
  const sources = page.getByRole("group", { name: "数据来源" });
  await expect(sources.getByRole("button", { name: "TMDB" })).toHaveAttribute("aria-pressed", "true");
  await sources.getByRole("button", { name: "TVDB" }).click();
  await expect(page).toHaveURL(/provider=tvdb/);
  await sources.getByRole("button", { name: "TMDB" }).click();
  await expect(cards).toHaveCount(1);
  await cards.first().click();
  await page.getByRole("button", { name: "返回搜索结果" }).click();
  await expect(cards).toHaveCount(1);
  await page.getByRole("button", { name: "关闭结果" }).click();
  await expect(page.getByRole("heading", { name: "新番海报墙" })).toBeVisible();
});

test("配色选择会保留，未选择时跟随系统", async ({ page }) => {
  const background = () =>
    page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  await page.emulateMedia({ colorScheme: "light" });
  await page.goto("/#/settings");
  const light = await background();
  await page.emulateMedia({ colorScheme: "dark" });
  const dark = await background();
  expect(dark).not.toBe(light);
  // 配色开关收在顶栏的「更多」菜单里。
  const more = page.getByLabel("更多", { exact: true });
  await more.click();
  await page.getByRole("button", { name: "浅色配色" }).click();
  expect(await background()).toBe(light);
  await page.reload();
  expect(await background()).toBe(light);
  await more.click();
  await page.getByRole("button", { name: "配色跟随系统" }).click();
  expect(await background()).toBe(dark);
});

test("确认条固定在视口底部，不遮挡所选发行包，错误显示在条内", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.route("**/api/work-searches/*/download", (route) =>
    route.fulfill({
      status: 422,
      json: { detail: { code: "NOT_SEASON_PACK", message: "清单未覆盖整季" } },
    }),
  );
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  const row = page.locator(".release").first();
  await row.getByRole("button", { name: "选择发行包" }).click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  await expect(dock).toBeInViewport({ ratio: 1 });
  await expect
    .poll(async () => {
      const a = (await row.boundingBox())!;
      const b = (await dock.boundingBox())!;
      return a.y + a.height <= b.y + 1;
    })
    .toBe(true);
  await dock.getByRole("button", { name: "确认下载" }).click();
  await expect(dock.getByText("清单未覆盖整季")).toBeVisible();
  await dock.getByRole("button", { name: "返回比较" }).click();
  await expect(dock).toHaveCount(0);
  await expect(page.getByText("清单未覆盖整季")).toHaveCount(0);
  await expect(
    row.getByRole("button", { name: "选择发行包" }),
  ).toBeFocused();
});

test("没选片源的片单在「进行中」等你处理，详情页指出下一步", async ({ page, request }) => {
  const reply = await request.post("/api/collections", {
    data: { work_ref: work, keys, policy: { preview: true, text_only: true } },
  });
  const id = (await reply.json()).id;
  try {
    const card = page
      .locator(".download-card")
      .filter({ has: page.locator('a[href="#/collections/' + id + '"]') });
    // 片库只列整理好的；这一张还没开始，只在那里留一个去「进行中」的入口。
    await page.goto("/#/collections");
    await expect(page.getByRole("heading", { level: 1, name: "片库" })).toBeVisible();
    await expect(page.getByRole("link", { name: /另有 \d+ 部还在进行中/ })).toBeVisible();
    await expect(card).toHaveCount(0);
    await page.getByRole("link", { name: /另有 \d+ 部还在进行中/ }).click();
    await expect(page.getByRole("heading", { level: 1, name: "进行中" })).toBeVisible();
    const waiting = page.getByRole("region", { name: "等你处理" });
    await expect(waiting.locator(card)).toBeVisible();
    await expect(card.getByText("等待选择片源", { exact: true })).toBeVisible();
    // 一条进度回答「能看了吗」，并说出卡在哪一步。
    const meter = card.getByRole("group", { name: /^已就绪 0\/\d+$/ });
    await expect(meter).toContainText("待选片源");
    await card.getByRole("link").click();
    await expect(
      page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "进行中" }),
    ).toHaveAttribute("aria-current", "page");
    await page.getByRole("button", { name: "去选片源" }).click();
    await expect(page.getByRole("heading", { name: "搜索发行包" })).toBeVisible();
    await page.getByRole("button", { name: "目标集", exact: true }).click();
    const episode = page.getByRole("button", { name: /S01E03/ });
    await expect(episode).toHaveAttribute("aria-expanded", "false");
    await episode.click();
    await expect(episode).toHaveAttribute("aria-expanded", "true");
    await expect(page.getByText("还没有对应这一集的文件。")).toBeVisible();
  } finally {
    expect((await request.delete("/api/collections/" + id)).ok()).toBe(true);
  }
});

test("各页在手机和平板宽度下都没有横向滚动", async ({ page, request }) => {
  const reply = await request.post("/api/collections", {
    data: { work_ref: work, keys, policy: { strict_simplified: true } },
  });
  const id = (await reply.json()).id;
  try {
    for (const width of [320, 390, 820]) {
      await page.setViewportSize({ width, height: 844 });
      for (const path of [
        "/wall",
        "/tracking",
        "/wall?q=" + encodeURIComponent("星轨档案") + "&provider=tmdb",
        "/work/tmdb/tv/900001",
        "/subjects/3101?review=1",
        "/collections",
        "/collections/" + id,
        "/activity",
        "/settings",
      ]) {
        await page.goto("/#" + path);
        await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
        await page.waitForTimeout(250);
        expect(
          await page.evaluate(
            () => document.documentElement.scrollWidth - window.innerWidth,
          ),
          path + " @ " + width,
        ).toBeLessThanOrEqual(0);
      }
    }
  } finally {
    expect((await request.delete("/api/collections/" + id)).ok()).toBe(true);
  }
});
