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
    await page.getByRole("link", { name: "回到 BD 片单" }).click();
    await expect(page).toHaveURL(new RegExp(`#/collections/${bd}$`));
    await expect(page.getByRole("navigation", { name: "这部作品的片单" })).toHaveCount(0);
  } finally {
    if (bd) await request.delete("/api/collections/" + bd);
    await request.delete("/api/collections/" + web);
  }
});
