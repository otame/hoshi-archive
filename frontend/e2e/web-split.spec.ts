import { expect, test, type APIRequestContext, type Page } from "./fixtures";

async function splitCollection(page: Page, request: APIRequestContext) {
  const c = await (await request.post("/api/collections", { data: {
    work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
    keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")),
  } })).json();
  expect(c.id).toBeTruthy();
  const targets = Array.from({ length: 46 }, (_, i) => ({
    key: "S01E" + String(i + 1).padStart(2, "0"), season: 1, episode: i + 1, title: "第 " + (i + 1) + " 集",
  }));
  const path = "/api/collections/" + c.id;
  const state = await (await request.get(path)).json();
  await page.route("**" + path, route =>
    route.fulfill({ json: { ...state, targets } }),
  );
  return { path, url: "/#/collections/" + c.id, id: c.id };
}

test("蜜柑上下半包显示覆盖集号，第二季散集不会重复加偏移", async ({ page, request }) => {
  const { path, url } = await splitCollection(page, request);
  await page.route("**" + path + "/searches", async route => {
    const response = await route.fetch();
    const result = await response.json();
    const source = result.items[0];
    const upper = { first: 1, last: 23, label: null };
    const lower = { first: 24, last: 46, label: 2 };
    result.items = [
      { ...source, id: "named", title: "福星小子 第二季 [01-23 合集]", pack_part: lower },
      { ...source, id: "local", title: "福星小子 [全23话]", pack_part: upper, pack_options: [upper, lower] },
      { ...source, id: "loose", title: "福星小子 S02E01", web_role: "episode", raw_episode: 1, fixed_offset: 23, target_key: "S01E24" },
    ];
    await route.fulfill({ response, json: result });
  });
  await page.route("**/api/searches/*/web-download", route =>
    route.fulfill({ status: 422, json: { detail: "测试已拦截提交" } }));
  await page.goto(url);
  await page.getByRole("button", { name: "片源与下载" }).click();
  await page.getByRole("button", { name: "WEB 完结" }).click();
  const sites = page.getByRole("group", { name: "片源站点" });
  await sites.getByLabel("蜜柑").check();
  await sites.getByLabel("Nyaa").uncheck();
  await sites.getByLabel("动漫花园").uncheck();
  await page.getByRole("button", { name: "搜索蜜柑" }).click();
  await page.getByRole("button", { name: /^喵萌奶茶屋/ }).click();
  await page.getByRole("button", { name: "搜索片源" }).click();
  const range = "第 2 季 → 第 24–46 集";
  await expect(page.locator(".release").filter({ hasText: "第二季" })).toContainText(range);
  const local = page.locator(".release").filter({ hasText: "全23话" });
  await expect(local).toContainText("只含第 1–23 集");
  const ep = page.getByRole("checkbox", { name: "S01E24" });
  await expect(ep).toBeChecked();
  await page.getByRole("button", { name: "从第 24 集开始" }).click();
  await expect(page.getByLabel("集号偏移")).toHaveValue("23");
  await expect(local).toContainText(range);
  await expect(ep).toBeChecked();
  await local.getByRole("button", { name: "选择整季包" }).click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  await expect(dock).toContainText(range);
  const post = page.waitForRequest("**/api/searches/*/web-download");
  await dock.getByRole("button", { name: "确认下载" }).click();
  expect((await post).postDataJSON()).toMatchObject({ episode_offset: 23, picks: [{ release_id: "local" }] });
});

test("手机上 23 个单集可全选、只加速公开任务并二次确认批量移除", async ({ page, request }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { path, url } = await splitCollection(page, request);
  const tasks = Array.from({ length: 23 }, (_, i) => ({
    id: String(i + 24), title: "单集 S01E" + (i + 24), status: "downloading",
    target_keys: ["S01E" + (i + 24)], boostable: i < 22, source: "mikan", progress: 0.2,
  }));
  const ids = tasks.map(t => t.id);
  const fixed = { id: "old", title: "已入库上半季", status: "retired", progress: 1 };
  await page.route("**/api/openlist", route => route.fulfill({ json: { connected: true } }));
  await page.route("**" + path + "/transfers", route => route.fulfill({ json: { items: [...tasks, fixed] } }));
  let boost: string[] = [];
  let removed: string[] = [];
  await page.route("**" + path + "/transfers/boost", route => {
    boost = route.request().postDataJSON().ids;
    return route.fulfill({ status: 202, json: { boosted: boost.length, skipped: [] } });
  });
  await page.route("**" + path + "/transfers/remove", route => {
    removed = route.request().postDataJSON().ids;
    return route.fulfill({ json: {
      removed: ids.slice(0, 22), skipped: [{ id: "46", reason: "已入库", code: "PUBLISHED" }],
      message: "已移除 22 个下载，跳过 1 个",
    } });
  });
  await page.goto(url);
  await page.getByRole("button", { name: "片源与下载" }).click();
  const panel = page.getByRole("region", { name: "下载器任务" });
  const select = panel.getByRole("button", { name: "多选", exact: true });
  await select.click();
  await expect(panel.getByRole("checkbox")).toHaveCount(23);
  await panel.getByRole("button", { name: "全选", exact: true }).click();
  await panel.getByRole("button", { name: "取消全选" }).click();
  await panel.getByRole("checkbox", { name: "选择下载 单集 S01E24" }).check();
  await panel.getByRole("checkbox", { name: "选择下载 单集 S01E46" }).check();
  await panel.getByRole("button", { name: "115 加速所选（1 个）" }).click();
  await expect(panel).toContainText("已发起 115 加速 1 个");
  expect(boost).toEqual(["24"]);
  await select.click();
  await panel.getByRole("button", { name: "全选", exact: true }).click();
  await expect(panel.getByRole("button", { name: "115 加速所选（22 个）" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  const remove = panel.getByRole("button", { name: "批量移除所选（23 个）" });
  await remove.click();
  await expect(panel).toContainText("不影响媒体库成品");
  await panel.getByRole("button", { name: "取消", exact: true }).click();
  expect(removed).toEqual([]);
  await remove.click();
  await panel.getByRole("button", { name: "确认移除 23 个下载" }).click();
  await expect(panel).toContainText("已移除 22 个下载，跳过 1 个");
  expect(removed).toEqual(ids);
  await expect(panel.locator(".transfer")).toHaveCount(2);
  await expect(panel.getByText("移除这个下载")).toHaveCount(1);
});

test("片库多选可为只有公开单集的片单发起加速", async ({ page, request }) => {
  const { id } = await splitCollection(page, request);
  await page.route("**/api/openlist", route => route.fulfill({ json: { connected: true } }));
  const listed = await (await request.get("/api/collections")).json();
  listed.items = listed.items.filter((c: {id: string}) => c.id === id);
  listed.items[0].download_progress = {
    count: 23, known: 23, finished: 0, completed_bytes: 23, total_bytes: 230,
    fraction: 0.1, statuses: ["downloading"], accelerable: 23,
  };
  await page.route("**/api/collections", route => route.fulfill({ json: listed }));
  let boosted: string[] = [];
  await page.route("**/api/cloud-boost", route => {
    boosted = route.request().postDataJSON().ids;
    return route.fulfill({ status: 202, json: { boosted: 23, skipped: [] } });
  });
  await page.goto("/#/collections");
  await page.getByRole("button", { name: "多选", exact: true }).click();
  const bar = page.getByRole("region", { name: "多选" });
  await bar.getByRole("button", { name: "全选", exact: true }).click();
  await bar.getByRole("button", { name: "115 加速" }).click();
  await expect.poll(() => boosted).toEqual([id]);
});
