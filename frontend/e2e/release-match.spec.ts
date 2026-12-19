import { expect, test } from "./fixtures";

test("BD 只折叠低相关结果，展开后能核对原因和选择发行包", async ({ page }) => {
  await page.goto("/#/work/tmdb/movie/900002");
  const search = page.getByRole("button", { name: "搜索片源", exact: true });
  await page.route("**/api/work-searches", async route => {
    const reply = await route.fetch();
    const result = await reply.json();
    const bd = result.items.find((row: { type: string }) => row.type === "bdrip");
    const items = [
      bd,
      { ...bd, id: "maybe", title: "星轨档案 Movie", match_level: "possible", match_reason: "请核对版本" },
      { ...bd, id: "short", title: "星轨档案 BDRip", match_level: "uncertain", match_reason: "只有系列名" },
      { ...bd, id: "tv", title: "星轨档案 S02", match_level: "conflict", match_reason: "标注为 TV 第2季", seeders: 999 },
    ];
    if (route.request().postDataJSON().query) items.splice(0, 2);
    await route.fulfill({ response: reply, json: { ...result, items } });
  });
  await search.click();
  const rows = page.locator(".release:visible");
  await expect(rows).toHaveCount(2);
  await expect(rows.first()).toContainText("高度匹配");
  await expect(rows.last()).toContainText("可能匹配");
  await page.getByLabel("发行包排序").selectOption("seeders");
  await expect(rows).toHaveCount(2);
  const conflict = page.locator("summary").filter({ hasText: "与目标作品不符" });
  await conflict.click();
  const tv = rows.filter({ hasText: "S02" });
  await expect(tv).toContainText("标注为 TV 第2季");
  await tv.getByRole("button", { name: "选择发行包" }).click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  await expect(dock).toContainText("标注为 TV 第2季");
  await conflict.click();
  await expect(dock).toBeHidden();
  await page.getByLabel("自定义搜索词").fill("星轨档案");
  await search.click();
  await expect(page.getByText(/另有 2 个结果/)).toBeVisible();
  await expect(rows).toHaveCount(0);
  await page.locator("summary").filter({ hasText: "信息不足" }).click();
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("只有系列名");
  await page.getByRole("combobox", { name: "片源类型" }).selectOption("remux");
  await expect(page.locator(".release-fold")).toHaveCount(0);
});
