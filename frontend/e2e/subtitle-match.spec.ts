import { expect, test } from "./fixtures";

test("字幕包按章节分级，折叠结果仍可预览，手填关键词后重新收起", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" },
      keys: ["movie"],
    },
  })).json();
  const post = "https://bbs.acgrip.com/thread-13613-1-1.html";
  const packs = [
    {
      label: "[ Love Live! 虹咲學園學園偶像同好會 完結篇 第2章 ][BDRip][1080p].rar",
      title: "Love Live! 虹咲學園學園偶像同好會 完結篇 第2章 / Love Live! Nijigasaki Gakuen School Idol Doukoukai Kanketsuhen",
      match_level: "exact", match_reason: "片名和章节相符",
    },
    { label: "合集.zip", match_level: "possible", match_reason: "包含目标章节" },
    { label: "系列名.7z", match_level: "uncertain", match_reason: "未标明章节" },
    { label: "第1章.rar", match_level: "conflict", match_reason: "章节不符，仅标注第1章" },
  ].map((item, i) => ({ ...item, post, source: "vcb", url: "pack-" + i }));
  await page.route("**/subtitle-packs?**", route => {
    const params = new URL(route.request().url()).searchParams;
    const items = params.get("source") !== "vcb" ? [] :
      params.get("keyword") || params.get("post") ? packs.slice(2) : packs;
    return route.fulfill({ json: { items, issues: [] } });
  });
  await page.goto("/#/collections/" + collection.id);
  await page.getByRole("button", { name: "字幕", exact: true }).click();
  const rows = page.locator(".pack-option:visible");
  await expect(rows).toHaveCount(2);
  await expect(page.getByText("2 个匹配 · 2 个已折叠")).toBeVisible();
  await expect(rows.first()).toContainText("高度匹配");
  await expect(rows.first()).toContainText("片名和章节相符");
  await expect(rows.last()).toContainText("可能匹配");
  await page.setViewportSize({ width: 390, height: 844 });
  const width = await rows.first().evaluate(row => row.scrollWidth - row.clientWidth);
  expect(width).toBeLessThanOrEqual(1);
  await expect(rows.first().getByRole("link")).toHaveAttribute("href", post);
  await page.getByText(/与目标作品不符/).click();
  await expect(rows.last()).toContainText("章节不符，仅标注第1章");
  await page.route("**/subtitle-packs/preview", route =>
    route.fulfill({ status: 422, json: { detail: "预览测试" } }));
  const preview = page.waitForRequest(req => req.url().endsWith("/preview") && req.method() === "POST");
  await rows.last().getByRole("button", { name: "预览匹配" }).click();
  expect((await preview).postDataJSON()).toEqual({ source: "vcb", post, url: "pack-3" });
  await page.getByLabel("字幕搜索片名").fill("系列名");
  await page.getByRole("button", { name: "搜索字幕包" }).click();
  await expect(page.getByText(/暂未找到能确认版本/)).toBeVisible();
  await expect(rows).toHaveCount(0);
  await expect(page.getByRole("link", { name: "用必应查找论坛原帖" })).toBeVisible();
  await page.getByText(/信息不足，待核对/).click();
  await expect(rows.first()).toContainText("未标明章节");
  await page.getByText("从 VCB 原帖读取附件", { exact: true }).click();
  await page.getByLabel("字幕帖地址").fill(post);
  await page.getByRole("button", { name: "读取附件", exact: true }).click();
  await expect(rows).toHaveCount(2);
  await expect(page.locator(".pack-fold")).toHaveCount(0);
});
