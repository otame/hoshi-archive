import { expect, test } from "./fixtures";

test("最近完结默认 WEB · 蜜柑挑整季包并按繁中硬字幕入库", async ({ page, request }) => {
  await page.clock.setFixedTime(new Date("2026-12-16T12:00:00+08:00"));
  await page.goto("/#/work/tmdb/tv/900022");
  const methods = page.getByRole("group", { name: "获取方式" });
  await expect(methods.getByRole("button")).toHaveCount(2);
  await expect(methods.getByRole("button", { name: /^整季下载/ })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: "WEB 完结" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "搜索蜜柑" }).click();
  await page.getByRole("button", { name: /^喵萌奶茶屋/ }).click();
  await expect(page.getByText(/已配齐 6\/6 集/)).toBeVisible();
  await page.getByRole("button", { name: "选择整季包" }).click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  await dock.getByLabel("WEB 字幕").selectOption("hardsub_zh_hant");
  await dock.getByRole("button", { name: "确认下载" }).click();
  await expect(page).toHaveURL(/collections\//);
  const cid = page.url().split("/").pop();
  await expect.poll(async () => {
    const c = await (await request.get("/api/collections/" + cid)).json();
    return [c.kind, c.source_tier, c.progress.published, c.report?.rows?.[0].subtitle_assumed];
  }, { timeout: 60000 }).toEqual(["archive", "web", 6, "hardsub_zh_hant"]);
  await page.goto("/#/tracking");
  await expect(page.getByRole("heading", { name: "订阅", level: 1 })).toBeVisible();
  await expect(page.locator('a[href="#/collections/' + cid + '"]')).toHaveCount(0);
});

test("蜜柑没有合集时优先 v2，片单用动漫花园补缺集", async ({ page, request }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/work/tmdb/tv/900001");
  await expect(page.getByRole("button", { name: "BD 收藏" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "WEB 完结" }).click();
  await page.getByRole("button", { name: "搜索蜜柑" }).click();
  await page.getByRole("button", { name: /^LoliHouse/ }).click();
  await expect(page.getByText(/已配齐 12\/12 集/)).toBeVisible();
  await expect(page.getByRole("button", { name: "选择整季包" })).toHaveCount(0);
  const choices = page.getByLabel("S01E01 候选");
  await expect(choices.locator("option:checked")).toContainText("01v2");
  await choices.selectOption({ index: 1 });
  await expect(choices.locator("option:checked")).not.toContainText("01v2");
  await page.getByLabel("集号偏移").fill("1");
  await expect(page.getByText("缺少 S01E01")).toBeVisible();
  await page.getByLabel("集号偏移").fill("0");
  await page.getByLabel("排除关键词").fill("v2");
  await expect(choices).toHaveCount(0);
  await page.getByLabel("排除关键词").clear();
  await page.getByRole("checkbox", { name: "S01E12" }).uncheck();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.getByRole("button", { name: /用 qB 下载所选 11 集/ }).click();
  await expect(page).toHaveURL(/collections\//);
  const url = page.url();
  const cid = url.split("/").pop();
  const state = async () => (await request.get("/api/collections/" + cid)).json();
  await expect.poll(async () => (await state()).progress.published, { timeout: 60000 }).toBe(11);
  await page.getByRole("button", { name: "片源与下载" }).click();
  await page.getByRole("button", { name: "WEB 完结" }).click();
  await page.getByRole("button", { name: "动漫花园" }).click();
  await page.getByRole("button", { name: "搜索片源" }).click();
  await page.getByRole("combobox", { name: "发布组" }).selectOption("喵萌奶茶屋");
  await expect(page.getByRole("button", { name: "选择整季包" })).toBeVisible();
  await expect(page.getByRole("checkbox", { name: "S01E01" })).toBeDisabled();
  await page.getByRole("button", { name: "用 qB 下载所选 1 集" }).click();
  await expect.poll(async () => (await state()).progress.published, { timeout: 60000 }).toBe(12);
  await expect(page).toHaveURL(url);
  const c = await state();
  expect(c.source_tier).toBe("web");
  expect(c.report.transfers).toHaveLength(12);
});

test("BD 筛选没有命中时可以直接查看本次搜索的 WEB 包", async ({ page }) => {
  await page.route("**/api/work-searches", async route => {
    const response = await route.fetch();
    const data = await response.json();
    data.items = data.items.filter((item: {type: string}) => item.type === "web");
    await route.fulfill({ response, json: data });
  });
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await page.getByRole("button", { name: "查看 WEB 发行包" }).click();
  await expect(page.locator(".release").first()).toContainText("WEB-DL");
  await page.getByRole("button", { name: "选择发行包" }).first().click();
  await expect(page.getByRole("region", { name: "确认发行包" }).getByLabel("WEB 字幕")).toHaveValue("hardsub_zh_hans");
});

test("公开 WEB 包可选 115，切回多季合集后只搜 BD", async ({ page }) => {
  await page.route("**/api/openlist", route => route.fulfill({ json: { connected: true } }));
  await page.route("**/api/searches/*/web-download", route => route.fulfill({
    status: 422, json: { detail: "演示环境未连接 115" },
  }));
  await page.goto("/#/work/tvdb/tv/810001");
  await page.getByRole("button", { name: "WEB 完结" }).click();
  await page.getByRole("button", { name: "动漫花园" }).click();
  await page.getByLabel("同时搜 Nyaa").check();
  await page.getByRole("button", { name: "搜索片源" }).click();
  await page.getByRole("button", { name: "选择整季包" }).click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  await dock.getByLabel("下载来源").selectOption({ label: "Nyaa" });
  await dock.getByLabel("下载方式").selectOption("115");
  await dock.getByLabel("WEB 字幕").selectOption("detect");
  const sent = page.waitForRequest("**/api/searches/*/web-download");
  await dock.getByRole("button", { name: "确认下载" }).click();
  const data = (await sent).postDataJSON();
  expect(data.downloader).toBe("115");
  expect(data.subtitle_assumption).toBe("detect");
  expect(data.picks).toHaveLength(1);
  expect(data.picks[0].target_key).toBeUndefined();
  await expect(dock).toContainText("演示环境未连接 115");
  await dock.getByRole("button", { name: "返回比较" }).click();
  await page.getByRole("button", { name: "多季合集" }).click();
  await expect(page.getByRole("button", { name: "WEB 完结" })).toHaveCount(0);
  await expect(page.getByRole("group", { name: "片源站点" })).toBeVisible();
  await expect(page.getByRole("region", { name: "散装单集" })).toHaveCount(0);
});

test("剧场版默认 BD，可切到 WEB 下载电影正片并按所选字幕入库", async ({ page, request }) => {
  await page.goto("/#/work/tmdb/movie/900002");
  await expect(page.getByRole("group", { name: "片源站点" })).toBeVisible();
  const target = page.getByRole("group", { name: "下载目标" });
  await expect(target.getByRole("button", { name: "BD 收藏" })).toHaveAttribute("aria-pressed", "true");
  await target.getByRole("button", { name: "WEB 电影" }).click();
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await page.getByRole("button", { name: "选择发行包" }).click();
  await expect(page.getByRole("region", { name: "散装单集" })).toHaveCount(0);
  await expect(page.getByLabel("集号偏移")).toHaveCount(0);
  const dock = page.getByRole("region", { name: "确认发行包" });
  await dock.getByLabel("WEB 字幕").selectOption("hardsub_zh_hant");
  await dock.getByRole("button", { name: "确认下载" }).click();
  await expect(page).toHaveURL(/collections\//);
  const cid = page.url().split("/").pop();
  await expect.poll(async () => {
    const c = await (await request.get("/api/collections/" + cid)).json();
    return [c.source_tier, c.progress.published, c.report?.rows?.[0].key, c.report?.rows?.[0].subtitle_assumed];
  }, { timeout: 60000 }).toEqual(["web", 1, "movie", "hardsub_zh_hant"]);
  await page.getByRole("button", { name: "片源与下载" }).click();
  await target.getByRole("button", { name: "WEB 电影" }).click();
  await page.getByText("手动导入磁力或种子", { exact: true }).click();
  await expect(page.getByLabel("WEB 字幕")).toHaveValue("hardsub_zh_hant");
  await expect(page.getByLabel("导入范围")).toHaveCount(0);
  await expect(page.getByLabel("合集偏移")).toHaveCount(0);
});
