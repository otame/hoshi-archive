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

test("电影搜索区分影院拍摄、原声和命中片段，并可核对多编码与礼仪短片清单", async ({ page }) => {
  let onlyMusic = false;
  await page.goto("/#/work/tmdb/movie/900002");
  await page.route("**/api/work-searches", async route => {
    const reply = await route.fetch();
    const result = await reply.json();
    const bd = result.items.find((row: { type: string }) => row.type === "bdrip");
    const items = [
      { ...bd, id: "bd-ok", title: "[Orbit] 星轨档案 (2026) 1080p BDRip FLAC", match_level: "exact", match_reason: "片名相符", match_fragment: "星轨档案" },
      { ...bd, id: "cam-hd", title: "[Sub] 星轨档案 (2026) 1080p HDCAM", type: "cam", match_level: "exact", match_reason: "片名相符", match_fragment: "星轨档案", seeders: 300 },
      { ...bd, id: "ost", title: "[Hi-Res] 星轨档案 主題歌 [FLAC]", type: "audio", match_level: "conflict", match_reason: "标注为主题曲或原声音乐，不含正片视频" },
    ];
    await route.fulfill({
      response: reply,
      json: { ...result, id: result.id + String(onlyMusic), items: onlyMusic ? items.slice(2) : items },
    });
  });
  await page.route("**/api/work-transfers/inspect", async route => {
    await route.fulfill({
      json: {
        title: "[Orbit] 星轨档案 (2026) 1080p BDRip FLAC",
        listed: true,
        subtitles: 0,
        content_kind: "video",
        keys: ["movie"],
        offset: 0,
        missing: [],
        already_published: [],
        ok: false,
        message: "正片有 2 种编码备选，请保留 1 个编码并排除其余版本",
        files: [
          { relative: "星轨档案 [1080p HEVC FLAC].mkv", keys: ["movie"], state: "duplicate", numbers: [], running: [], season: null, special: false, recap: false, confirmed: false, encoding: "1080p · HEVC · FLAC", size_bytes: 700_000_000 },
          { relative: "星轨档案 [1080p AVC FLAC].mkv", keys: ["movie"], state: "duplicate", numbers: [], running: [], season: null, special: false, recap: false, confirmed: false, encoding: "1080p · AVC · FLAC", size_bytes: 820_000_000 },
        ],
        bonus_files: [
          { relative: "星轨档案 观影礼仪短片 [1080p HEVC].mkv", kind: "manner", group: "观影礼仪短片", encoding: "1080p · HEVC", size_bytes: 13_000_000 },
          { relative: "星轨档案 舞台问候 [1080p HEVC].mkv", kind: "greeting", group: "舞台问候", encoding: "1080p · HEVC", size_bytes: 95_000_000 },
        ],
      },
    });
  });

  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  const rows = page.locator(".release:visible");
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("命中「星轨档案」");
  await expect(rows.first()).toContainText("BDRip");
  // BD 目标下，1080p HDCAM 折叠在下方而不是混进 BD 候选。
  const camFold = page.locator("summary").filter({ hasText: "影院拍摄，未达到影碟目标" });
  await expect(camFold).toBeVisible();
  await camFold.click();
  const camRow = page.locator(".release:visible").filter({ hasText: "HDCAM" });
  await expect(camRow).toContainText("高度匹配");
  await expect(camRow).toContainText("影院拍摄");
  await camRow.getByRole("button", { name: "选择发行包" }).click();
  await expect(page.getByRole("region", { name: "确认发行包" })).toContainText("影院拍摄版本");

  // 切回正片 BD，点「核对文件清单」可看到编码备选和独立的观影礼仪/舞台问候短片。
  await rows.first().getByRole("button", { name: "选择发行包" }).click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  await dock.getByRole("button", { name: "核对文件清单" }).click();
  await expect(dock).toContainText("正片有 2 种编码备选");
  await expect(dock).toContainText("附加短片 2 个（不计入正片覆盖）");
  await dock.locator("summary").filter({ hasText: "附加短片 · 2 个" }).click();
  await expect(dock).toContainText("观影礼仪");
  await expect(dock).toContainText("舞台问候");
  const files = { "星轨档案 [1080p HEVC FLAC].mkv": "movie", "星轨档案 [1080p AVC FLAC].mkv": "" };
  await dock.getByRole("button", { name: "只保留此编码" }).first().click();
  const checked = page.waitForRequest("**/api/work-transfers/inspect");
  await dock.getByRole("button", { name: "重新核对" }).click();
  expect((await checked).postDataJSON().files).toEqual(files);
  await page.route("**/api/work-searches/*/download", route =>
    route.fulfill({ status: 409, json: { detail: "模拟下载" } }));
  const submitted = page.waitForRequest("**/api/work-searches/*/download");
  await dock.getByRole("button", { name: "确认下载" }).click();
  expect((await submitted).postDataJSON()).toMatchObject({ release_id: "bd-ok", files });

  // 原声和主题曲折叠在一起，没有「选择」入口；一个正片都没有时直接说明。
  const music = page.locator("summary").filter({ hasText: "原声或音乐，不含正片（1）" });
  await music.click();
  const ost = page.locator(".release:visible").filter({ hasText: "主題歌" });
  await expect(ost).toContainText("不含正片");
  await expect(ost.getByRole("button")).toHaveCount(0);
  onlyMusic = true;
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await expect(page.getByText("没有搜到正片：1 个结果都是主题曲或原声音乐")).toBeVisible();
  await expect(music).toBeVisible();
});
