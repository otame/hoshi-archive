import { expect, test } from "./fixtures";

test("最近完结默认 WEB · 三站合搜，选蜜柑整季包按繁中硬字幕入库", async ({ page, request }) => {
  await page.clock.setFixedTime(new Date("2026-12-16T12:00:00+08:00"));
  await page.goto("/#/work/tmdb/tv/900022");
  const methods = page.getByRole("group", { name: "获取方式" });
  await expect(methods.getByRole("button")).toHaveCount(2);
  await expect(methods.getByRole("button", { name: /^整季下载/ })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: "WEB 完结" })).toHaveAttribute("aria-pressed", "true");
  const sites = page.getByRole("group", { name: "片源站点" });
  await expect(sites.getByLabel("Nyaa")).toBeChecked();
  await expect(sites.getByLabel("动漫花园")).toBeChecked();
  await sites.getByLabel("蜜柑").check();
  const search = page.getByRole("button", { name: "搜索片源", exact: true });
  await expect(page.getByRole("button", { name: "搜索蜜柑" })).toHaveCount(0);
  await search.click();
  const group = page.getByRole("button", { name: /^喵萌奶茶屋/ });
  await expect(group).toBeVisible();
  await expect(search).toBeDisabled();
  await group.click();
  await expect(page.getByText(/已配齐 6\/6 集/)).toBeVisible();
  await expect(search).toBeEnabled();
  const title = page.getByLabel("搜索蜜柑番剧");
  await title.clear();
  await expect(search).toBeDisabled();
  await expect(group).toHaveCount(0);
  await title.fill("潮汐");
  await title.press("Enter");
  await expect(group).toHaveAttribute("aria-pressed", "false");
  const sent = page.waitForRequest("**/api/work-searches");
  await group.click();
  expect((await sent).postDataJSON()).toMatchObject({
    sources: ["nyaa", "dmhy", "mikan"], bangumi_id: "9004", subgroup_id: "382",
  });
  await expect(page.getByText(/已配齐 6\/6 集/)).toBeVisible();
  await page.getByRole("button", { name: "选择整季包" }).click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  const origins = dock.getByLabel("下载来源");
  await expect(origins.locator("option")).toHaveText(["动漫花园", "蜜柑", "Nyaa"]);
  await origins.selectOption({ label: "蜜柑" });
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

test("蜜柑匹配多个作品时先选作品，字幕组读取失败可用搜索片源重试", async ({ page }) => {
  await page.route("**/api/tracking/mikan/*/subgroups", route =>
    route.fulfill({ status: 503, json: { detail: "字幕组暂时不可用" } }), { times: 1 });
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: "WEB 完结" }).click();
  await page.getByRole("group", { name: "片源站点" }).getByLabel("蜜柑").check();
  await page.getByLabel("搜索蜜柑番剧").fill("星");
  const search = page.getByRole("button", { name: "搜索片源" });
  await search.click();
  const hits = page.getByRole("group", { name: "蜜柑搜索结果" });
  await expect(hits.getByRole("button")).toHaveCount(2);
  await expect(search).toBeDisabled();
  await hits.getByRole("button", { name: "星轨档案" }).click();
  await expect(page.getByText("字幕组暂时不可用")).toBeVisible();
  await search.click();
  await expect(page.getByRole("group", { name: "选择字幕组" })).toBeVisible();
  await expect(search).toBeDisabled();
});

test("蜜柑没有合集时优先 v2，片单用动漫花园补缺集", async ({ page, request }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/work/tmdb/tv/900001");
  await expect(page.getByRole("button", { name: "BD 收藏" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "WEB 完结" }).click();
  const sites = page.getByRole("group", { name: "片源站点" });
  await sites.getByLabel("Nyaa").uncheck();
  await sites.getByLabel("动漫花园").uncheck();
  const search = page.getByRole("button", { name: "搜索片源" });
  await expect(search).toBeDisabled();
  await sites.getByLabel("蜜柑").check();
  await expect(page.getByRole("button", { name: /^搜索(蜜柑|片源)$/ })).toHaveText(["搜索片源"]);
  const searchedGroups: string[] = [];
  page.on("request", req => {
    if (req.url().endsWith("/api/work-searches")) searchedGroups.push(req.postDataJSON().subgroup_id);
  });
  await search.click();
  await page.getByRole("button", { name: /^喵萌奶茶屋/ }).click();
  await expect(page.getByRole("button", { name: "选择整季包" })).toBeVisible();
  await page.getByRole("button", { name: /^LoliHouse/ }).click();
  await expect(page.getByRole("button", { name: "选择整季包" })).toHaveCount(0);
  await expect(page.getByText(/已配齐 12\/12 集/)).toBeVisible();
  expect(searchedGroups).toEqual(["382", "370"]);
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
  await sites.getByLabel("Nyaa").uncheck();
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

test("WEB 连续编号可整季负偏移，也能把个别发布手动指定给缺集", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/openlist", route => route.fulfill({ json: { connected: true } }));
  await page.route("**/api/work-searches", async route => {
    const response = await route.fetch();
    const result = await response.json();
    const source = result.items.find((item: { web_role: string }) => item.web_role === "episode");
    result.occupied_keys = ["S01E12"];
    result.items = Array.from({ length: 12 }, (_, i) => ({
      ...source, id: "ep" + (50 + i), title: "【示例组】【星轨档案】【" + (50 + i) + "】【GB_MP4】【1920X1080】",
      web_role: "episode", raw_episode: 50 + i, target_key: null,
    })).reverse();
    result.items.push({ ...source, id: "bd", web_role: null, skip_reason: "蓝光或原盘" });
    result.items.push({ ...source, id: "alt50", title: "【示例组】【星轨档案】【50】【BIG5_MP4】", raw_episode: 50 });
    await route.fulfill({ response, json: result });
  });
  await page.route("**/api/searches/*/web-download", route =>
    route.fulfill({ status: 422, json: { detail: "演示拦截下载" } }));
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: "WEB 完结" }).click();
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  const singles = page.getByRole("region", { name: "散装单集" });
  const offset = singles.getByLabel("集号偏移", { exact: true });
  const first = singles.getByRole("checkbox", { name: "S01E01" });
  await expect(first).toBeDisabled();
  const adjustFirst = singles.getByRole("button", { name: "手动匹配 S01E01" });
  await adjustFirst.click();
  const manual = singles.getByLabel("S01E01 的单集发布");
  await expect(manual.locator('option[value="bd"]')).toHaveCount(0);
  await manual.selectOption("ep50");
  await expect(singles.getByRole("button", { name: "用 qB 下载所选 1 集" })).toBeEnabled();
  await manual.selectOption("");
  await expect(first).toBeDisabled();
  await singles.getByRole("button", { name: "收起 S01E01" }).click();
  await singles.getByRole("button", { name: /第 50 集 → S01E01/ }).click();
  await expect(offset).toHaveValue("-49");
  await expect(singles.getByRole("button", { name: "用 qB 下载所选 11 集" })).toBeEnabled();
  await offset.fill("-1000");
  await expect(offset).toHaveAttribute("aria-invalid", "true");
  await expect(singles.getByRole("button", { name: /用 qB 下载/ })).toBeDisabled();
  await offset.clear();
  await offset.pressSequentially("-49");
  await expect(first).toBeChecked();
  await expect(singles.getByRole("button", { name: "手动匹配 S01E12" })).toHaveCount(0);
  await singles.getByRole("button", { name: "清空" }).click();
  await adjustFirst.click();
  await manual.selectOption("ep52");
  await expect(first).toBeChecked();
  await expect(singles.getByRole("checkbox", { name: "S01E03" })).toBeDisabled();
  await singles.getByRole("button", { name: "手动匹配 S01E02" }).click();
  await expect(singles.getByLabel("S01E02 的单集发布").locator('option[value="ep52"]')).toBeDisabled();
  await singles.getByRole("checkbox", { name: "S01E02" }).check();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  const sent = page.waitForRequest("**/api/searches/*/web-download");
  await singles.getByRole("button", { name: "用 qB 下载所选 2 集" }).click();
  const data = (await sent).postDataJSON();
  expect(data).toMatchObject({ episode_offset: -49, downloader: "qb", picks: [
    { target_key: "S01E01", release_id: "ep52", episode_offset: -51 },
    { target_key: "S01E02", release_id: "ep51" },
  ] });
  expect(data.picks[1].episode_offset).toBeUndefined();
  const downloader = singles.getByLabel("下载方式");
  await expect(downloader).toHaveValue("qb");
  await downloader.selectOption("115");
  const cloud = page.waitForRequest("**/api/searches/*/web-download");
  await singles.getByRole("button", { name: "用 115 下载所选 2 集" }).click();
  expect((await cloud).postDataJSON()).toEqual({ ...data, downloader: "115" });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await singles.getByRole("button", { name: "自动选齐" }).click();
  await expect(singles.getByRole("checkbox", { name: "S01E03" })).toBeChecked();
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
  await expect(page.getByLabel("动漫花园")).toBeChecked();
  await expect(page.getByLabel("Nyaa")).toBeChecked();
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
  const sites = page.getByRole("group", { name: "片源站点" });
  await expect(sites.getByLabel("蜜柑")).not.toBeChecked();
  await sites.getByLabel("动漫花园").uncheck();
  const sent = page.waitForRequest("**/api/work-searches");
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  expect((await sent).postDataJSON()).toMatchObject({ target: "web", sources: ["nyaa"] });
  await expect(page.getByRole("button", { name: "选择发行包" })).toBeVisible();
  await sites.getByLabel("动漫花园").check();
  await expect(page.getByRole("button", { name: "选择发行包" })).toHaveCount(0);
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await page.getByRole("button", { name: "选择发行包" }).click();
  await expect(page.getByRole("region", { name: "散装单集" })).toHaveCount(0);
  await expect(page.getByLabel("集号偏移")).toHaveCount(0);
  const dock = page.getByRole("region", { name: "确认发行包" });
  await expect(dock.getByLabel("下载来源").locator("option")).toHaveText(["动漫花园", "Nyaa"]);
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

test("特别篇可以只选一集，并单独用 WEB 检索", async ({ page }) => {
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: /^整季下载/ }).click();
  await page.getByLabel("下载季", { exact: true }).selectOption("0");
  const specials = page.getByRole("group", { name: "下载哪几集特别篇" });
  await expect(specials).toContainText("已选 2/2 集");
  await specials.getByRole("checkbox", { name: /^S00E01/ }).uncheck();
  await expect(page.locator(".season-facts")).toContainText("已选 1 集");
  await page.getByRole("button", { name: "WEB 完结" }).click();
  const request = page.waitForRequest((r) => r.url().endsWith("/api/work-searches") && r.method() === "POST");
  await page.getByRole("button", { name: "搜索", exact: false }).first().click();
  expect((await request).postDataJSON()).toMatchObject({ target: "web", keys: ["S00E02"] });
  expect((await (await request).response())!.ok()).toBeTruthy();
});
