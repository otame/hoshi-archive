import { expect, test } from "./fixtures";

test.beforeEach(async ({ page }) => {
  // 「潮汐电台」在这个日期默认打开订阅面板。
  await page.clock.setFixedTime(new Date("2026-10-18T12:00:00+08:00"));
  await page.goto("/#/work/tmdb/tv/900022");
});

test("连续选两部番，先选的字幕组名单晚到也不会改掉后选的订阅", async ({ page }) => {
  await page.route("**/api/tracking/mikan/search?*", (route) =>
    route.fulfill({ json: { items: [
      { mikan_bangumi_id: "101", title: "第一部" },
      { mikan_bangumi_id: "102", title: "第二部" },
    ] } }),
  );
  let releaseFirst = () => {};
  const held = new Promise<void>((resolve) => (releaseFirst = resolve));
  const url = (id: string) => "https://mikanani.me/RSS/Bangumi?bangumiId=" + id + "&subgroupid=9" + id;
  await page.route(/\/api\/tracking\/mikan\/\d+\/subgroups$/, async (route) => {
    const id = route.request().url().split("/").at(-2)!;
    if (id === "101") await held;
    await route.fulfill({ json: { items: [
      { subgroup_id: "9" + id, name: "字幕组" + id, rss_url: url(id) },
    ] } });
  });
  await page.route(/\/api\/tracking\/mikan\/\d+\/subgroups\/\d+$/, (route) =>
    route.fulfill({ json: { releases: [] } }),
  );
  await page.route("**/api/subscriptions/preview", (route) => route.fulfill({ json: {} }));

  await page.getByRole("button", { name: "搜索蜜柑" }).click();
  const first = page.waitForRequest("**/mikan/101/subgroups");
  await page.getByRole("button", { name: "第一部" }).click();
  const request = await first;
  await page.getByRole("button", { name: "第二部" }).click();
  await expect(page.getByRole("button", { name: "字幕组102" })).toBeVisible();
  releaseFirst();
  // 旧请求可以被取消，也可以等到它的响应后忽略。
  await (await request.response())?.finished();
  const preview = page.waitForRequest("**/api/subscriptions/preview");
  await page.getByRole("button", { name: "试匹配预览" }).click();
  expect((await preview).postDataJSON().feeds).toEqual([
    { type: "mikan", bangumi_id: "102", subgroup_id: "9102", subgroup_name: "字幕组102", url: url("102") },
  ]);

  // 改选的番剧读不到字幕组时，不能只凭番剧编号提交。
  await page.route("**/mikan/101/subgroups", (route) =>
    route.fulfill({ status: 503, json: { detail: "字幕组暂时不可用" } }),
  );
  await page.getByRole("button", { name: "第一部" }).click();
  await expect(page.getByText("字幕组暂时不可用")).toBeVisible();
  await expect(page.getByRole("button", { name: "开启追番订阅" })).toBeDisabled();
});

test("蜜柑和自定义 RSS 各自保留草稿，只提交当前来源的地址", async ({ page }) => {
  const custom = page.getByRole("button", { name: "自定义 RSS" });
  const mikan = page.getByRole("button", { name: "Mikan 蜜柑" });
  const url = page.getByLabel("自定义 HTTPS RSS 地址");
  const preview = page.getByRole("button", { name: "试匹配预览" });
  const customUrl = "https://example.com/series.xml";
  await page.route("**/api/subscriptions/preview", (route) => route.fulfill({ json: {} }));
  async function previewFeed() {
    const request = page.waitForRequest("**/api/subscriptions/preview");
    await preview.click();
    await expect(page.getByRole("region", { name: "试匹配预览结果" })).toBeVisible();
    return (await request).postDataJSON().feeds[0];
  }

  await custom.click();
  await url.fill(customUrl);
  await mikan.click();
  await expect(preview).toBeDisabled();
  await page.getByRole("button", { name: "搜索蜜柑" }).click();
  const selected = await previewFeed();
  expect(selected.type).toBe("mikan");
  expect(selected.url).toContain("/RSS/Bangumi?");

  await custom.click();
  await expect(url).toHaveValue(customUrl);
  await url.fill(customUrl + "?new=1");
  expect(await previewFeed()).toEqual({ type: "custom_rss", url: customUrl + "?new=1" });
  await mikan.click();
  await expect(page.locator(".subscribe-chosen code")).toHaveText(selected.url);
  expect(await previewFeed()).toEqual(selected);
});
