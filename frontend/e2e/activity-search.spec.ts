import { expect, test } from "./fixtures";

test("日志可从侧栏打开，近期操作显示为中文", async ({ page }) => {
  await page.goto("/#/wall");
  await page.getByRole("link", {name: "日志", exact: true}).click();
  await expect(page.getByRole("heading", {name: "活动日志"})).toBeVisible();
  await expect(page.getByRole("button", { name: "关键动态", pressed: true })).toBeVisible();
  await page.getByRole("button", { name: "系统", exact: true }).click();
  await expect(page.getByText("暂无「系统」记录")).toBeVisible();
  await page.getByRole("button", { name: "全部过程" }).click();
  await expect(page.getByRole("list", {name: "最近活动"})).toContainText("服务启动");
  await page.getByRole("button", { name: /待处理\s*0/ }).click();
  await expect(page.getByText("暂无「待处理」记录")).toBeVisible();
});

test("搜索结果带真实图片，可区分同名作品并进入片源页", async ({ page }) => {
  await page.goto("/#/wall?q=" + encodeURIComponent("星轨档案") + "&provider=tmdb");
  const results = page.getByRole("region", {name: "搜索结果"});
  const tv = results.getByRole("button", {name: /星轨档案.*2023/});
  await expect(tv).toBeVisible();
  await expect.poll(() => tv.locator("img").evaluate((el: HTMLImageElement) => el.naturalWidth)).toBeGreaterThan(0);
  await expect(results.getByRole("button", {name: /星轨档案.*2001/})).toBeVisible();
  await tv.click();
  await expect(page.getByRole("button", {name: "搜索片源", exact: true})).toBeVisible();
});

test("搜索结果按已入库片源显示 BD / WEB 角标", async ({ page }) => {
  const base = {kind: "tv", provider: "tmdb", year: 2023, poster: "/art/cover-1.jpg", overview: ""};
  const state = (library_source: string | null, extra = {}) => ({
    in_library: library_source !== null, plex_downloaded: false, library_source,
    library_source_reason: library_source === "bd" ? "filename_bd" : library_source, library_count: 12, ...extra,
  });
  await page.route("**/api/works?**", route => route.fulfill({json: {items: [
    {...base, source_id: "1", title: "角标蓝光", library_state: state("bd", {plex_downloaded: true})},
    {...base, source_id: "2", title: "角标网络", library_state: state("web")},
    {...base, source_id: "3", title: "角标混合", library_state: state("mixed")},
    {...base, source_id: "4", title: "角标待确认", library_state: state("unknown")},
    {...base, source_id: "5", title: "角标未入库", library_state: state(null)},
    {...base, source_id: "6", title: "角标无状态"},
  ]}}));
  await page.goto("/#/wall?q=badge&provider=tmdb");
  const results = page.getByRole("region", {name: "搜索结果"});
  const card = (title: string) => results.locator(".work-result-card", {hasText: title});
  await expect(card("角标蓝光").locator(".library-check-bd")).toHaveText("BD");
  await expect(card("角标蓝光").locator(".library-check")).toHaveAttribute("title", "Plex 已入库 · BD（文件名/压制组特征） · 12 集");
  await expect(card("角标蓝光")).toHaveAccessibleName(/已入库 BD/);
  await expect(card("角标网络").locator(".library-check-web")).toHaveText("WEB");
  await expect(card("角标混合").locator(".library-check-mixed")).toHaveText("BD/WEB");
  await expect(card("角标待确认").locator(".library-check-unknown")).toBeVisible();
  await expect(card("角标待确认")).toHaveAccessibleName(/已入库 · 查看片源/);
  await expect(card("角标未入库").locator(".library-check")).toHaveCount(0);
  await expect(card("角标无状态").locator(".library-check")).toHaveCount(0);
  // 角标贴在封面左下角，不溢出封面。
  const inside = await card("角标混合").evaluate(el => {
    const cover = el.querySelector(".result-cover")!.getBoundingClientRect();
    const badge = el.querySelector(".library-check")!.getBoundingClientRect();
    return badge.left >= cover.left && badge.right <= cover.right && badge.bottom <= cover.bottom;
  });
  expect(inside).toBeTruthy();
});

test("搜索卡片在单、多结果与窄屏时可读，并在图片失效后使用缩略图", async ({ page }) => {
  const work = {
    title: "星际列车特别篇".repeat(15), original_title: "The Lost Rail ".repeat(12),
    kind: "tv", source_id: "432847", provider: "tvdb", year: 2024,
    overview: "远方都市的车站里藏着横跨世纪的秘密。".repeat(40),
    poster: "/test-missing-poster.jpg", poster_fallback: "/art/cover-1.jpg",
  };
  await page.route("**/test-missing-poster.jpg", route => route.fulfill({status:404,body:""}));
  await page.route("**/api/works?**", route => {
    const many = new URL(route.request().url()).searchParams.get("q") === "many";
    return route.fulfill({json:{items:many ? [work, {...work,source_id:"2",poster:null, poster_fallback:null}] : [work]}});
  });
  await page.goto("/#/wall?q=one&provider=tvdb");
  const results = page.getByRole("region", {name: "搜索结果"});
  const card = results.locator(".work-result-card").first();
  await expect(card.locator("img")).toHaveAttribute("src", "/art/cover-1.jpg");
  expect((await results.boundingBox())!.width).toBeLessThanOrEqual(861);
  await page.goto("/#/wall?q=many&provider=tvdb");
  await expect(results.getByRole("button", {name: /查看片源/})).toHaveCount(2);
  await expect(results.getByText("暂无封面")).toBeVisible();
  for (const width of [1440,390]) {
    await page.setViewportSize({width,height:900});
    const layout = await card.evaluate(el => {
      const check = (cls: string) => {
        const text = el.querySelector(cls)!;
        return text.clientHeight / parseFloat(getComputedStyle(text).lineHeight);
      };
      const image = el.querySelector(".result-cover")!.getBoundingClientRect();
      return {lines:check(".result-overview"), titleLines:check("strong"), imageWidth:image.width, fits:el.getBoundingClientRect().right <= innerWidth};
    });
    expect(layout.fits).toBeTruthy();
    expect(layout.lines).toBeLessThanOrEqual(2.1);
    expect(layout.titleLines).toBeLessThanOrEqual(2.1);
    expect(layout.imageWidth).toBeGreaterThanOrEqual(80);
  }
});
