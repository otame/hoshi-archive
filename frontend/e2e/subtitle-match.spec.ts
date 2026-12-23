import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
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

test("同名字幕挡住写入时标出来，对比后逐集选择替换或保留", async ({ page, request }) => {
  const keys = Array.from({ length: 6 }, (_, i) => "S01E0" + (i + 1));
  const order = async (preview: boolean) => {
    const created = await request.post("/api/collections", {
      data: {
        work_ref: { provider: "tmdb", kind: "tv", source_id: "900022" },
        keys,
        policy: { preview, text_only: true },
      },
    });
    expect(created.ok(), await created.text()).toBeTruthy();
    const path = "/api/collections/" + (await created.json()).id;
    const search = await (
      await request.post(path + "/searches", { data: { sources: ["nyaa"] } })
    ).json();
    const pack = search.items.find((i: { type: string }) => i.type === "web");
    expect(
      (await request.post(path + "/transfers", { data: { release_id: pack.id } })).ok(),
    ).toBeTruthy();
    return path;
  };
  type File = { kind: string; key: string; destination: string };
  const files = async (path: string) =>
    ((await (await request.post(path + "/plans", { data: {} })).json()).files || []) as File[];

  const draft = await order(true);
  await expect.poll(async () => (await files(draft)).length, { timeout: 30_000 }).toBe(12);
  const sides = (await files(draft)).filter((f) => f.kind === "subtitle").map((f) => f.destination);
  await request.delete(draft);
  mkdirSync(dirname(sides[0]), { recursive: true });
  writeFileSync(sides[0], "");
  const other = "[Script Info]\nScriptType: v4.00+\n[Events]\nFormat: Layer, Start, End, Style, Text\n" +
    "Dialogue: 0,0:00:00.10,0:00:00.90,Default,别处放的字幕\n";
  writeFileSync(sides[1], other);

  const path = await order(false);
  try {
    await page.goto("/#/collections/" + path.split("/").pop());
    await expect(page.getByText(/字幕已匹配但没有写入/)).toBeVisible({ timeout: 30_000 });
    const episode = (key: string) => page.getByRole("button", { name: new RegExp("^" + key) });
    await expect(episode("S01E01")).toContainText("字幕冲突");
    await expect(page.getByRole("group", { name: "处理同名字幕" })).toContainText("2 集的字幕还没有写入");

    // 空文件不能保留，只能换。
    await episode("S01E01").click();
    const choice = page.getByRole("group", { name: "选择字幕" });
    await expect(choice).toContainText("不能用：文件是空的");
    await expect(choice.getByRole("button", { name: "保留现有的" })).toBeDisabled();
    await choice.getByRole("button", { name: "换成新匹配的" }).click();
    expect(readFileSync(sides[0], "utf8")).toBe("");
    await choice.getByRole("button", { name: "确认替换" }).click();
    await expect(episode("S01E01")).toContainText("已入库");
    expect(readFileSync(sides[0], "utf8").length).toBeGreaterThan(0);

    await episode("S01E02").click();
    await expect(choice).toContainText("别处放的字幕");
    await expect(choice).toContainText("不是片库写入的");
    await choice.getByRole("button", { name: "保留现有的" }).click();
    await expect(episode("S01E02")).toContainText("已入库");
    await expect(episode("S01E02")).not.toContainText("字幕冲突");
    expect(readFileSync(sides[1], "utf8")).toBe(other);
  } finally {
    await request.delete(path).catch(() => {});
  }
});

test("一卷多集章节预排批量确认、特别篇待核与只补 S00 字幕入口", async ({ page, request }) => {
  const keys = Array.from({ length: 12 }, (_, i) => `S01E${String(i + 1).padStart(2, "0")}`);
  const collection = await (
    await request.post("/api/collections", {
      data: {
        work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
        keys,
      },
    })
  ).json();
  const cid = collection.id as string;
  try {
    // 模拟片单报告里有一卷未匹配合并视频和一条待核特别篇，以展示章节预排与特别篇待核队列。
    await page.route(`**/api/collections/${cid}`, async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      const resp = await route.fetch();
      const body = await resp.json();
      body.report = {
        ...body.report,
        transfers: [{ id: "t1", title: "Silver Wing BD", status: "ready" }],
        videos: [
          {
            asset_id: "t1:Vol.01.mkv",
            relative: "Vol.01.mkv",
            transfer_id: "t1",
            keys: [],
            mapping: null,
          },
        ],
        scope_candidates: [
          { asset_id: "t1:SP/Short01.mkv", relative: "SP/Short01.mkv", season: 0, keys: [] },
        ],
      };
      return route.fulfill({ response: resp, json: body });
    });

    let confirmedMappings: Record<string, string[]> | null = null;
    await page.route(`**/api/collections/${cid}/media-review`, (route) =>
      route.fulfill({
        json: {
          volumes: [
            {
              transfer_id: "t1",
              title: "Silver Wing BD",
              ready_count: 1,
              items: [
                {
                  asset_id: "t1:Vol.01.mkv",
                  relative: "Vol.01.mkv",
                  transfer_id: "t1",
                  volume_number: 1,
                  season: 1,
                  duration_seconds: 5760,
                  duration_clock: "1:36:00",
                  chapters: [
                    { start: 0, end: 1440, clock: "0:00", title: "Chapter 01" },
                    { start: 1440, end: 2880, clock: "24:00", title: "Chapter 02" },
                  ],
                  episode_count: 4,
                  starts: [0, 1440, 2880, 4320],
                  basis: "每章约 24:00，一章一集",
                  sure: true,
                  status: "ready",
                  keys: ["S01E01", "S01E02", "S01E03", "S01E04"],
                  reason: "",
                },
                {
                  asset_id: "t1:Vol.02.mkv",
                  relative: "Vol.02.mkv",
                  transfer_id: "t1",
                  volume_number: 2,
                  season: 1,
                  duration_seconds: 5760,
                  duration_clock: "1:36:00",
                  chapters: [],
                  episode_count: null,
                  starts: [],
                  basis: "",
                  sure: false,
                  status: "pending",
                  keys: [],
                  reason: "没有可用的章节",
                },
              ],
            },
          ],
          specials: [
            {
              asset_id: "t1:SP/Short01.mkv",
              relative: "SP/Short01.mkv",
              transfer_id: "t1",
              status: "pending",
              duration_seconds: 185,
              duration_clock: "3:05",
              detected_date: "2025-04-01",
              suggested_key: null,
              checks: { title: "none", date: "match", runtime: "mismatch" },
              basis: "",
              reason: "视频时长（3:05）与 S00E01 片长（24:00）不符",
              in_scope: false,
            },
          ],
          s00_targets: [
            {
              key: "S00E01",
              season: 0,
              episode: 1,
              title: "银翼特别篇",
              date: "2025-04-01",
              runtime: 24,
              occupied: false,
            },
          ],
          occupied: [],
          token: "tok-review",
        },
      }),
    );
    await page.route(`**/api/collections/${cid}/media-review/volumes`, async (route) => {
      confirmedMappings = route.request().postDataJSON().mappings;
      return route.fulfill({ json: { confirmed: 1, episodes: 4 } });
    });

    await page.goto(`/#/collections/${cid}`);
    const panel = page.getByRole("region", { name: "合并视频预排与特别篇待核" });
    await expect(panel).toContainText("一卷多集 · 章节预排");
    await expect(panel).toContainText("预排 S01E01–S01E04（4 集）");
    await expect(panel).toContainText("没有可用的章节");
    await expect(panel).toContainText("特别篇待核（1）");
    await expect(panel).toContainText("视频时长（3:05）与 S00E01 片长（24:00）不符");

    await panel.getByText("章节预览（2 章）").click();
    await expect(panel).toContainText("Chapter 01");
    await panel.getByRole("button", { name: /批量确认所选/ }).click();
    await expect.poll(() => confirmedMappings).toEqual({
      "t1:Vol.01.mkv": ["S01E01", "S01E02", "S01E03", "S01E04"],
    });

    // 从「逐集状态」点击「只补单集 / S00 字幕」进入只补字幕入口。
    await page.route(`**/api/collections/${cid}/subtitle-only`, (route) => {
      if (route.request().method() === "GET") {
        return route.fulfill({
          json: {
            work_folder: "星轨档案 (2023)",
            episodes: [
              {
                key: "S00E01",
                season: 0,
                episode: 1,
                title: "特别篇",
                date: "2023-10-01",
                runtime: 24,
                in_collection: false,
                in_plex_snapshot: false,
                video_path: "/tv/星轨档案 (2023)/S00/S00E01.mkv",
                video_relative: "星轨档案 (2023)/S00/S00E01.mkv",
                existing_subtitles: [],
              },
            ],
            videos: [
              {
                path: "/tv/星轨档案 (2023)/S00/S00E01.mkv",
                relative: "星轨档案 (2023)/S00/S00E01.mkv",
                matched_key: "S00E01",
                existing_subtitles: [],
              },
            ],
            has_draft: false,
            draft_items: [],
          },
        });
      }
      return route.fulfill({
        json: {
          key: "S00E01",
          video_path: "/tv/星轨档案 (2023)/S00/S00E01.mkv",
          video_relative: "星轨档案 (2023)/S00/S00E01.mkv",
          subtitle_path: "/tv/星轨档案 (2023)/S00/S00E01.zh.srt",
          subtitle_relative: "星轨档案 (2023)/S00/S00E01.zh.srt",
          language: "zh-Hans",
          replaced: false,
          already_present: false,
        },
      });
    });

    await page.getByRole("button", { name: "只补单集 / S00 字幕" }).click();
    const subOnly = page.getByLabel("只补单集或特别篇字幕");
    await expect(subOnly).toContainText("未在 Plex 认领快照");
    await subOnly.locator('input[type="file"]').setInputFiles({
      name: "S00E01.chs.srt",
      mimeType: "text/plain",
      buffer: Buffer.from("1\n00:00:00,100 --> 00:00:02,000\n特别篇测试对白。\n"),
    });
    await subOnly.getByRole("button", { name: "只补写这份字幕" }).click();
    await expect(subOnly).toContainText("已为 S00E01 补写字幕：星轨档案 (2023)/S00/S00E01.zh.srt");
  } finally {
    await request.delete(`/api/collections/${cid}`).catch(() => {});
  }
});
