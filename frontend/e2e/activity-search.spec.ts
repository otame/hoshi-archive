import { expect, test } from "@playwright/test";

test("日志可从侧栏打开，近期操作显示为中文", async ({ page }) => {
  await page.goto("/#/wall");
  await page.getByRole("link", {name: "日志", exact: true}).click();
  await expect(page.getByRole("heading", {name: "活动日志"})).toBeVisible();
  await expect(page.getByRole("list", {name: "最近活动"})).toContainText("服务启动");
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
