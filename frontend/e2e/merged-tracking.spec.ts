import { expect, libraryAsList, test } from "./fixtures";

// 番播完以后收 BD，会在追更片单旁边另建一张收藏片单，BD 入库时把追更的 WEB 版换掉。
// 界面把这两张当成一页：从哪里点进来都是 BD 那一页，追更片单收进它的「记录」。
// 用一部别的用例不碰的演示番，免得和订阅用例抢同一季。
const work = { provider: "tmdb", kind: "tv", source_id: "900025" };
const keys = Array.from({ length: 6 }, (_, i) => "S01E0" + (i + 1));
const feed = {
  type: "mikan",
  bangumi_id: "9004",
  subgroup_id: "382",
  subgroup_name: "喵萌奶茶屋",
  url: "https://mikanani.me/RSS/Bangumi?bangumiId=9004&subgroupid=382",
};

test("追更片单停订、BD 片单包含这一季以后，两张片单算一页", async ({ page, request }) => {
  const subscribed = await request.post("/api/subscriptions", {
    data: { work_ref: work, keys, feeds: [feed] },
  });
  expect(subscribed.ok()).toBe(true);
  const web = (await subscribed.json()).collection.id as string;
  let bd = "";
  try {
    // 还在追更时各是各的；停订以后再收 BD。
    expect((await request.delete(`/api/collections/${web}/subscription`)).ok()).toBe(true);
    const made = await request.post("/api/collections", {
      data: { work_ref: work, keys, policy: { text_only: true } },
    });
    expect(made.ok()).toBe(true);
    bd = (await made.json()).id as string;

    // 从片库、订阅页、日志这些地方点进追更片单，换成 BD 那一页；按后退回到原来的页面。
    await libraryAsList(page);
    await page.goto("/#/collections");
    // 片库里只有 BD 那一张。
    await expect(page.locator(`a[href="#/collections/${bd}"]`).first()).toBeVisible();
    await expect(page.locator(`a[href="#/collections/${web}"]`)).toHaveCount(0);
    await page.goto("/#/collections/" + web);
    await expect(page).toHaveURL(new RegExp(`#/collections/${bd}$`));
    await expect(page.getByRole("group", { name: "片单内容" })).toBeVisible();
    // 这部番只剩一页：没有季切换。
    await expect(page.getByRole("navigation", { name: "这部作品的片单" })).toHaveCount(0);
    await page.goBack();
    await expect(page).toHaveURL(/#\/collections$/);
    await page.goForward();
    await expect(page).toHaveURL(new RegExp(`#/collections/${bd}$`));

    // 追更时的记录在「记录」里：订阅页那种带着标签页的链接，换过去以后还是那个标签页。
    await page.goto("/#/collections/" + web + "?tab=history");
    await expect(page).toHaveURL(new RegExp(`#/collections/${bd}\\?tab=history$`));
    await expect(page.getByRole("button", { name: "记录", pressed: true })).toBeVisible();
    const record = page.getByRole("region", { name: "追更记录" });
    await expect(record).toContainText("这一季先追更收了 6 集 WEB 版");
    // 追更片单自己的记录直接列在这里。
    await expect(record.locator("ol.history li").first()).toBeVisible();
    // 点开看的就是追更片单本身。
    await record.getByRole("link", { name: "打开追更片单 →" }).click();
    await expect(page).toHaveURL(new RegExp(`#/collections/${web}\\?record=1$`));
    await expect(page.getByText("这里留着追更时的记录")).toBeVisible();
    const seasons = page.getByRole("navigation", { name: "这部作品的片单" });
    await expect(seasons.getByRole("link")).toHaveCount(2);
    await expect(seasons.locator('[aria-current="page"]')).toContainText("追更");
    await expect(seasons.locator('[aria-current="page"]')).toHaveAttribute("href", `#/collections/${web}?record=1`);
    await page.getByRole("link", { name: "回到 BD 片单" }).click();
    await expect(page).toHaveURL(new RegExp(`#/collections/${bd}$`));
    await expect(page.getByRole("navigation", { name: "这部作品的片单" })).toHaveCount(0);

    // BD 换到一半，第 1、3 集在库里还是追更的 WEB 版。旧记录没有选中项时不猜字幕类型。
    await page.route(new RegExp(`/api/collections/${bd}(\\?.*)?$`), async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      for (const s of body.siblings || [])
        if (s.id === web)
          s.web_episodes = [{
            key: "S01E01", published: true, downloaded: true, tier: "web",
            local_simplified: true, subtitle_satisfied: true,
            subtitle: { id: "track:2", source: "embedded", language: "zh-Hans" },
            destination: "/volume1/bangumi/S01E01.mkv",
          }, {
            key: "S01E03", published: true, downloaded: true, tier: "web",
            local_simplified: true, subtitle_satisfied: true,
          }];
      await route.fulfill({ response, json: body });
    });
    await page.goto(`/#/collections/${bd}?tab=targets`);
    const episode = (key: string) =>
      page.locator(".ep", { has: page.locator(".ep-key", { hasText: key }) });
    const onWeb = episode("S01E01").locator(".ep-states");
    await expect(onWeb).toContainText("追更 WEB");
    await expect(onWeb).toContainText("内封简中");
    await expect(onWeb).toContainText("已入库");
    await expect(onWeb).toContainText("BD 未下载");
    await expect(onWeb).not.toContainText("缺片");
    // 追更时没收到的集照旧是缺片。
    await expect(episode("S01E02").locator(".ep-states")).toContainText("缺片");
    await expect(episode("S01E03").locator(".ep-states")).toContainText("字幕已满足");
    await episode("S01E01").locator(".ep-row").click();
    await expect(episode("S01E01").locator(".ep-detail")).toContainText("/volume1/bangumi/S01E01.mkv");
  } finally {
    if (bd) await request.delete("/api/collections/" + bd);
    await request.delete("/api/collections/" + web);
  }
});
