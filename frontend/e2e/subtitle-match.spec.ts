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
    const episode = (key: string) => page.locator("button.ep-row").filter({ hasText: new RegExp("^" + key) });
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
                existing_subtitles: [], unplayable_subtitles: [],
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
          removed: [], kept: [], repaired_head: false,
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

test("字幕来源很慢时能看到等了多久，失败、没有结果和取消分开说", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" }, keys: ["movie"] },
  })).json();
  const asked: URLSearchParams[] = [];
  let release = () => {};
  const held = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/subtitle-packs?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    asked.push(params);
    const answer = { items: [], issues: [], source: params.get("source"), cached: false, elapsed: 0.4, last_success: null };
    if (params.get("source") === "vcb") {
      if (!params.get("refresh")) await held;
      return route.fulfill({ json: answer }).catch(() => {});
    }
    return route.fulfill({
      json: params.get("refresh")
        ? { ...answer, elapsed: 3.2, last_success: new Date().toISOString() }
        : { ...answer, issues: [{ message: "字幕站点响应超时" }], last_success: "2026-01-02T03:04:00+00:00" },
    });
  });
  try {
    await page.goto("/#/collections/" + collection.id);
    await page.getByRole("button", { name: "字幕", exact: true }).click();
    const forum = page.locator(".pack-source", { hasText: "VCB 字幕论坛" });
    const group = page.locator(".pack-source", { hasText: "喵萌奶茶屋" });
    await expect(forum).toContainText(/已等 [1-9]\d* 秒/);
    await expect(group).toContainText("查询失败，不代表没有字幕");
    await expect(group).toContainText("字幕站点响应超时");
    await expect(group).toContainText("上次成功");
    await group.getByRole("button", { name: "重试" }).click();
    await expect(group).toContainText("查询成功，没有匹配的字幕包");
    await expect(group).toContainText("用时 3.2 秒");
    // 等待期间页面照常可用，取消以后不再改写结果。
    await forum.getByRole("button", { name: "取消" }).click();
    await expect(forum).toContainText("已取消");
    release();
    await expect(forum).toContainText("已取消");
    await forum.getByRole("button", { name: "重试" }).click();
    await expect(forum).toContainText("查询成功，没有匹配的字幕包");
    expect(asked.filter((p) => p.get("refresh") === "true")).toHaveLength(2);
  } finally {
    release();
    await request.delete("/api/collections/" + collection.id).catch(() => {});
  }
});

test("核对匹配时说明库里装错的集、片外对白和写入进度", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" }, keys: Array.from({ length: 12 }, (_, i) => `S01E${String(i + 1).padStart(2, "0")}`) },
  })).json();
  const items = ["01", "02", "03"].map((n) => ({
    id: "i" + n, label: `[Orbit] Hoshi Kiroku - 0${n}.chs.ass`, language: "zh-Hans",
    hint: "S01E" + n, preview: ["第" + n + "集对白"], review_reason: "", unavailable: "",
  }));
  const managed = (key: string, content: string | null) => ({
    name: `Hoshi Kiroku - ${key}.zh.ass`, language: "zh-Hans", managed: true, same: [], content_key: content,
  });
  let draft = {
    id: "d1", name: "整季.zip", confirmed: false, issues: [], items,
    rows: [
      { key: "S01E01", title: "", keep: true, selected: "", existing: "", overruns: {}, existing_files: [managed("S01E01", null)] },
      { key: "S01E02", title: "", keep: false, selected: "i02", existing: "", existing_files: [managed("S01E02", "S01E10")],
        overruns: { i02: { state: "tail", text: "超出的像是片尾说明或宣传：23:52–24:07" } } },
      { key: "S01E03", title: "", keep: false, selected: "i03", existing: "", existing_files: [],
        overruns: { i01: { state: "body", text: "字幕时间轴超出视频" } } },
    ] as Record<string, unknown>[],
  };
  let sent: Record<string, unknown> | null = null;
  await page.route("**/subtitle-packs?**", (route) => route.fulfill({ json: { items: [], issues: [] } }));
  await page.route("**/subtitle-packs/preview", (route) => route.fulfill({ json: { draft } }));
  await page.route("**/subtitle-packs/confirm", (route) => {
    sent = route.request().postDataJSON();
    const written: Record<string, string> = { S01E02: "written", S01E03: "blocked" };
    draft = { ...draft, confirmed: true, rows: draft.rows.map((r) => ({ ...r, written: written[String(r.key)] })) };
    return route.fulfill({ json: { confirmed: 2 } });
  });
  try {
    await page.goto("/#/collections/" + collection.id);
    await page.getByRole("button", { name: "字幕", exact: true }).click();
    const review = page.getByRole("region", { name: "整季匹配预览" });
    await expect(review).toContainText("S01E02 现在是 S01E10 的内容");
    await expect(review).toContainText("会换下片库以前写的 1 份同语言字幕");
    await expect(review).toContainText("超出的像是片尾说明或宣传");
    await review.getByRole("button", { name: "调整 S01E03" }).click();
    await expect(review.getByLabel("S01E03 的字幕文件").locator("option", { hasText: "001.chs" })).toBeDisabled();
    await review.getByRole("button", { name: "调整 S01E02" }).click();
    await review.getByLabel(/两份都留/).check();
    await expect(review).not.toContainText("会换下片库以前写的");
    await review.getByRole("button", { name: "确认匹配（2 集）" }).click();
    await expect(page.getByText("匹配 2 集 · 待写入 2 集")).toBeVisible();
    expect(sent).toEqual({ id: "d1", choices: { S01E02: "i02", S01E03: "i03" }, overrides: [], keep_old: ["S01E02"] });
    await expect(page.getByText(/匹配 2 集 · 已写入 1 集 · 写入受阻 1 集/)).toBeVisible({ timeout: 10_000 });
  } finally {
    await request.delete("/api/collections/" + collection.id).catch(() => {});
  }
});

test("固定偏移、独立片尾和分段电影都先预览，确认后才写", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" }, keys: ["movie"] },
  })).json();
  const cid = collection.id as string;
  const film = "/movies/Orbit/Orbit.mkv";
  await page.route(`**/api/collections/${cid}`, async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const body = await response.json();
    body.report = { ...body.report, rows: [{ key: "movie", published: true, downloaded: true, destination: film, subtitle_satisfied: true }] };
    return route.fulfill({ response, json: body });
  });
  await page.route("**/subtitle-packs?**", (route) => route.fulfill({ json: { items: [], issues: [] } }));
  const posts: Record<string, unknown>[] = [];
  const cue = { text: "片尾第一句", start: 31.5, end: 33 };
  await page.route("**/subtitle-timing?**", (route) => {
    const tried = new URL(route.request().url()).searchParams.get("offset");
    const offset = tried ? Number(tried) : 2.02;
    return route.fulfill({ json: {
      key: "movie", video: film, duration: 6912.41, file: "Orbit.zh.ass", identity: "v1", managed: true,
      files: [{ name: "Orbit.zh.ass", language: "zh-Hans", managed: true }], writes_to: "Orbit.zh.ass", blocked: "",
      cues: 47, first: 10, last: 6900, end: 6950, coverage: null, reference: { label: "英语", language: "en" },
      state: "offset", suggested: 2.02, offset, message: "字幕应当再晚约 2.02 秒，三段的差值一致。确认后才会写入。",
      windows: ["head", "middle", "tail"].map((segment) => ({ segment, samples: 47, before: 13, after: 41, offset: 2.02 })),
      samples: [{ segment: "head", text: "港口的灯又亮了", start: 10, end: 12, reference: 12.02 }],
      endings: [
        { path: "/movies/Orbit/Other/ED JP.mkv", name: "ED JP.mkv", language: "ja", duration: 674.17, total: 7586.58, blocked: "", cues: [cue] },
        { path: "/movies/Orbit/Other/ED EN.mkv", name: "ED EN.mkv", language: "en", duration: 600, total: 7512.41, blocked: "", cues: [cue] },
      ],
    } });
  });
  await page.route("**/subtitle-timing", (route) => {
    posts.push(route.request().postDataJSON());
    return route.fulfill({ json: {} });
  });
  const part = (n: number, suggested: string | null) => ({
    path: `/movies/Orbit/Orbit - pt${n}.mkv`, name: `Orbit - pt${n}.mkv`, duration: 3200 + n * 100, subtitles: [], satisfied: false, suggested,
  });
  const fits = (second: string, text = "") => ({
    "/movies/Orbit/Orbit - pt1.mkv": { state: "ok", text: "" },
    "/movies/Orbit/Orbit - pt2.mkv": { state: second, text },
  });
  const option = (id: string, fit: object) => ({ id, label: id + ".chs.ass", language: "zh-Hans", start: 12, end: 3290, preview: ["对白"], fits: fit });
  await page.route("**/subtitle-only", (route) => route.fulfill({ json: {
    root: "/movies", work_folder: "Orbit", episodes: [], videos: [], has_draft: true, draft_items: [],
    movie_parts: {
      note: "", segments: [part(1, "01"), part(2, "02")],
      options: [option("01", fits("ok")), option("02", fits("conflict", "字幕时间轴超出视频")), option("03", fits("ok"))],
    },
  } }));
  await page.route("**/subtitle-only/parts", (route) => {
    posts.push(route.request().postDataJSON());
    return route.fulfill({ json: { written: ["a", "b"] } });
  });
  try {
    await page.goto("/#/collections/" + cid);
    await page.getByRole("button", { name: "字幕", exact: true }).click();
    await page.getByRole("button", { name: "核对时间" }).click();
    const timing = page.locator(".subtitle-timing");
    await expect(timing).toContainText("三段的差值一致");
    await expect(timing.getByRole("row", { name: /片中/ })).toContainText("13 句41 句");
    await expect(timing).toContainText("平移后 00:12.02");
    await timing.getByLabel("平移秒数").fill("1.5");
    await expect(timing.getByRole("button", { name: /^确认平移/ })).toBeDisabled();
    await timing.getByRole("button", { name: "预览效果" }).click();
    await expect(timing).toContainText("平移后 00:11.50");
    expect(posts).toEqual([]);
    await timing.getByRole("button", { name: "确认平移 +1.50 秒" }).click();
    await expect(timing).toContainText("已确认平移 +1.50 秒");
    expect(posts.pop()).toEqual({ key: "movie", file: "Orbit.zh.ass", identity: "v1", offset: 1.5 });

    const ending = timing.locator(".pack-option", { hasText: "ED JP.mkv" });
    await expect(ending).toContainText("接在正片后共 2:06:26.58");
    await ending.getByRole("button", { name: "给这一段写入 1 句" }).click();
    expect(posts).toEqual([]);
    await ending.getByRole("button", { name: "确认写入" }).click();
    await expect(timing).toContainText("已给 ED JP.mkv 写入 1 句字幕");
    expect(posts.pop()).toMatchObject({ ending: "/movies/Orbit/Other/ED JP.mkv" });

    await page.getByRole("button", { name: "只补单集/S00" }).click();
    const parts = page.getByRole("region", { name: "分段电影的字幕" });
    await expect(parts).toContainText("有冲突");
    const confirm = parts.getByRole("button", { name: /^确认写入/ });
    await expect(confirm).toBeDisabled();
    await parts.getByLabel("第 2 段的字幕").selectOption("03");
    await confirm.click();
    await expect(parts).toContainText("已写入 2 段的字幕");
    expect(posts.pop()).toEqual({
      choices: { "/movies/Orbit/Orbit - pt1.mkv": "01", "/movies/Orbit/Orbit - pt2.mkv": "03" }, replace: false,
    });
  } finally {
    await request.delete("/api/collections/" + cid).catch(() => {});
  }
});

test("字幕包按语言整批选择并指定语言，季别没确认时对比开头，不能预览的包不影响原来的选择", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" }, keys: Array.from({ length: 12 }, (_, i) => `S01E${String(i + 1).padStart(2, "0")}`) },
  })).json();
  const item = (id: string, n: string, language: string, extra = {}) => ({
    id, label: `[Orbit] Hoshi Kiroku [${n}].${id}.ass`, language, hint: "S01E" + n, written_as: `.${language === "und" ? "und" : "zh"}.ass`,
    preview: ["第" + n + "集对白"], review_reason: "", unavailable: "", bonus: false, ...extra,
  });
  const doubt = { season_open: true, review_reason: "没有标明是第几季，只对上了集号" };
  const draft = {
    id: "d1", name: "整季.zip", confirmed: false, issues: [],
    items: [
      item("s1", "01", "zh-Hans"), item("s2", "02", "zh-Hans"), item("t1", "01", "zh-Hant"), item("t2", "02", "zh-Hant"),
      item("u3", "03", "und"), item("q4", "04", "zh-Hans", doubt),
      item("sp", "SP", "zh-Hans", { bonus: true, hint: null, review_reason: "片头、片尾或特典，需手动核对" }),
    ],
    rows: ["01", "02", "03", "04"].map((n) => ({
      key: "S01E" + n, title: "", keep: false, selected: { "01": "s1", "02": "s2", "03": "u3" }[n] || "",
      existing: "", existing_files: [], overruns: {},
    })),
  };
  const packs = ["合集.rar", "另一版.zip"].map((label, i) => ({
    label, source: "vcb", url: "pack-" + i, post: "", match_level: "exact", match_reason: "",
  }));
  let sent: Record<string, unknown> | null = null;
  await page.route("**/subtitle-packs?**", (route) => route.fulfill({ json: {
    items: new URL(route.request().url()).searchParams.get("source") === "vcb" ? packs : [], issues: [],
  } }));
  await page.route("**/subtitle-packs/preview", (route) => route.request().method() === "GET"
    ? route.fulfill({ json: { draft } })
    : route.fulfill({ status: 422, json: { detail: "不处理嵌套压缩包：里面还有「第一季/BD.rar」" } }));
  await page.route("**/subtitle-packs/opening?**", (route) => route.fulfill({ json: {
    key: "S01E04",
    current: { label: "内封 日语", lines: [{ start: 12, text: "おはよう" }], message: "" },
    candidate: { label: "q4", lines: [{ start: 13, text: "早上好" }], message: "" },
    choices: [],
  } }));
  await page.route("**/subtitle-packs/confirm", (route) => {
    sent = route.request().postDataJSON();
    return route.fulfill({ json: { confirmed: 4 } });
  });
  try {
    await page.goto("/#/collections/" + collection.id);
    await page.getByRole("button", { name: "字幕", exact: true }).click();
    const review = page.getByRole("region", { name: "整季匹配预览" });
    const batch = review.getByRole("group", { name: "按语言整批选择" });
    await expect(batch).toContainText("另有特典 1 份");
    await batch.getByRole("button", { name: "选繁体中文（2 份）" }).click();
    await expect(review.getByText("[Orbit] Hoshi Kiroku [02].t2.ass")).toBeVisible();

    // 一个包预览失败：说明原因，已经选好的不变，失败过的包标出来。
    const nested = page.locator(".pack-option", { hasText: "合集.rar" });
    await nested.getByRole("button", { name: "预览匹配" }).click();
    await expect(page.getByText(/「整季.zip」的预览和已选的集没有变/)).toBeVisible();
    await expect(nested).toContainText("第一季/BD.rar");
    await expect(page.locator(".pack-option", { hasText: "另一版.zip" })).not.toContainText("没能预览");
    await expect(review.getByText("[Orbit] Hoshi Kiroku [02].t2.ass")).toBeVisible();

    await expect(review).toContainText("写入 .und.ass");
    await review.getByRole("button", { name: "这 1 份都是简体" }).click();
    await expect(review).not.toContainText("写入 .und.ass");

    await expect(review.getByText("3 / 4 集")).toBeVisible();
    await review.getByRole("button", { name: "已核对是这一季，按集号选中" }).click();
    await review.getByRole("button", { name: "调整 S01E04" }).click();
    await review.getByRole("button", { name: "对比开头的对白" }).click();
    await expect(review.getByLabel("现在的字幕开头")).toContainText("おはよう");
    await expect(review.getByLabel("选中的字幕开头")).toContainText("早上好");
    await page.setViewportSize({ width: 390, height: 844 });
    expect(await review.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
    await review.getByRole("button", { name: "确认匹配（4 集）" }).click();
    await expect.poll(() => sent).toEqual({
      id: "d1", choices: { S01E01: "t1", S01E02: "t2", S01E03: "u3", S01E04: "q4" },
      overrides: ["S01E04"], languages: { u3: "zh-Hans" },
    });
  } finally {
    await request.delete("/api/collections/" + collection.id).catch(() => {});
  }
});

test("逐集状态按选用的字幕标出内封或外挂和语言，待写入时优先提示", async ({ page, request }) => {
  const embedded = { id: "track:2", source: "embedded", language: "zh-Hans" };
  const sidecar = { id: "sidecar:1", source: "sidecar", language: "zh-Hans" };
  const rows = [
    { local_simplified: true, subtitle: embedded },
    { local_simplified: true, subtitle: sidecar },
    { subtitle: { ...embedded, language: "zh-Hant" } },
    // 片源有简中，用户另选了繁中外挂。
    { local_simplified: true, subtitle: { id: "up", source: "upload", language: "zh-Hant" } },
    { subtitle: { ...sidecar, language: "zh" } },
    { local_simplified: true, subtitle: sidecar, subtitle_published: false },
  ].map((row, i) => ({
    key: "S01E0" + (i + 1), published: true, downloaded: true, subtitle_satisfied: true, ...row,
  }));
  const created = await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "tv", source_id: "900025" },
      keys: rows.map((r) => r.key),
    },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const { id } = await created.json();
  const path = "/api/collections/" + id;
  await page.route("**" + path, async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    return route.fulfill({ response, json: { ...body, report: { ...body.report, rows } } });
  });
  try {
    await page.goto("/#/collections/" + id + "?tab=targets");
    await expect(page.locator(".ep-states")).toContainText([
      "内封简中", "外挂简中", "内封繁中", "外挂繁中", "外挂中文", "字幕待写入",
    ]);
  } finally {
    await request.delete(path);
  }
});

test("片尾之后还有几条的字幕单独提示，看过以后确认正片完整", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" }, keys: ["movie"] },
  })).json();
  const path = "/api/collections/" + collection.id;
  const reason = "有对白可能超出片长，核对后再选用：片内对白到 24:05，片长 24:06，另有 11 条在片外（24:22–24:49）";
  const row = {
    key: "movie", status: "published", downloaded: true, published: true, subtitle_satisfied: false,
    subtitle_pending: true, source: "/movies/Orbit.mkv", issues: [],
    subtitle_review: { id: "sidecar:1", label: "Orbit.zh.ass", reason },
    candidates: [{
      id: "sidecar:1", label: "Orbit.zh.ass", source: "sidecar", language: "zh-Hans", purpose: "dialogue",
      needs_assignment: true, warning: reason,
    }],
  };
  await page.route("**" + path, async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const body = await response.json();
    return route.fulfill({ response, json: { ...body, report: { ...body.report, rows: [row] } } });
  });
  const decisions: unknown[] = [];
  await page.route("**/api/issues/**", (route) => {
    decisions.push(route.request().postDataJSON());
    return route.fulfill({ json: {} });
  });
  try {
    await page.goto("/#/collections/" + collection.id);
    const episode = page.getByRole("button", { name: /^电影/ });
    await expect(episode).toContainText("片外字幕待核对");
    await episode.click();
    const review = page.getByRole("group", { name: /片外字幕核对$/ });
    await expect(review).toContainText("24:22–24:49");
    await expect(review).toContainText("字幕文件不会改动");
    await review.getByRole("button", { name: "正片字幕完整，使用这份" }).click();
    await expect.poll(() => decisions).toEqual([
      { action: "subtitle", key: "movie", candidate_id: "sidecar:1" },
    ]);
  } finally {
    await request.delete(path).catch(() => {});
  }
});

test("逐集列出字幕的语言、配音和所在位置，入库预览里决定外挂去留并试听没标语言的音轨", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" }, keys: ["movie"] },
  })).json();
  const path = "/api/collections/" + collection.id;
  const dubbed = {
    id: "track:1", label: "简体", source: "embedded", language: "zh-Hans", purpose: "dialogue", dub: "普通话", default: true,
  };
  const row = {
    key: "movie", status: "ready", downloaded: true, published: false, subtitle_satisfied: false, subtitle_pending: true,
    source: "/downloads/Orbit.mkv", audio_unmarked: 1, subtitle_open: true, subtitle: dubbed, issues: [],
    candidates: [
      dubbed,
      { id: "up", label: "Orbit.sc.ass", source: "upload", language: "zh-Hans", purpose: "dialogue", language_source: "inherited",
        written_as: ".zh.ass", copies: [
          { kind: "record", label: "Orbit.sc.ass", path: "/data/a.ass" }, { kind: "library", label: "Orbit.zh.ass", path: "/movies/Orbit.zh.ass" },
        ] },
      { id: "again", label: "重复的一份", source: "sidecar", language: "zh-Hans", same_as: "up" },
    ],
  };
  await page.route("**" + path, async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const body = await response.json();
    return route.fulfill({ response, json: { ...body, report: { ...body.report, rows: [row] } } });
  });
  let skipped = false;
  const decisions: unknown[] = [];
  const track = {
    index: 1, language: null, title: "", codec: "FLAC", channels: "2.0", default: true, note: null as unknown, state: "unmarked",
    plex: { language: "en", label: "English (FLAC Stereo)", selected: true },
  };
  await page.route("**" + path + "/plans", (route) => route.fulfill({ json: {
    id: "p1", plan_version: "p1", files: [], issues: [],
    summary: {
      added: 1, replaced: 0, kept: 0, conflicts: 0, extras_added: 0, removed_files: 0, removed_bytes: 0, removed_subtitles: 0,
      replacements: [], old_extras: [], audio_unmarked: ["movie"], sidecars_skipped: skipped,
      held_subtitles: [{ relative: "Subs/特别篇.sc.ass", video: "特别篇.mkv", reason: "waiting" }],
      sidecars: [{ key: "movie", label: "Orbit.sc.ass", language: "zh-Hans", format: "ass", end: 3411.77, embedded: "简体" }],
    },
  } }));
  await page.route("**/api/issues/**", (route) => {
    decisions.push(route.request().postDataJSON());
    skipped = true;
    return route.fulfill({ json: {} });
  });
  await page.route("**" + path + "/audio-tracks**", (route) => route.fulfill({ json: {
    key: "movie", file: "Orbit.mkv", duration: 6000, release: "", claims: ["ja"], tracks: [track], plex_message: "",
  } }));
  await page.route("**" + path + "/audio-tracks/clip?**", (route) => route.fulfill({ status: 200, contentType: "audio/wav", body: "" }));
  await page.route("**" + path + "/audio-tracks/note", (route) => {
    const body = route.request().postDataJSON();
    decisions.push(body);
    track.note = { language: body.language, text: body.text, stale: false };
    return route.fallback();
  });
  try {
    await page.goto("/#/collections/" + collection.id);
    const episode = page.getByRole("button", { name: /^电影/ });
    await expect(episode).toContainText("字幕待确认");
    await episode.click();
    const options = page.getByRole("list", { name: /的可选字幕$/ });
    await expect(options.getByRole("listitem")).toHaveCount(2);
    await expect(options).toContainText("对应普通话配音");
    await expect(options).toContainText("沿用同一份以前确认的");
    await expect(options).toContainText("媒体库 /movies/Orbit.zh.ass");
    // 写进媒体库的字幕只用文件夹里的名字，不再出现包里的原名。
    await expect(options.getByRole("button", { name: "Orbit.zh.ass · 选用" })).toBeVisible();
    await expect(options).not.toContainText("Orbit.sc.ass");
    await expect(page.getByText(/还不是你的选择/)).toBeVisible();

    await page.getByRole("button", { name: "入库预览", exact: true }).click();
    await page.getByRole("button", { name: "生成预览" }).click();
    await page.getByText("1 份字幕等待确认集号").click();
    await expect(page.getByText("Subs/特别篇.sc.ass")).toBeVisible();
    const sidecars = page.getByRole("group", { name: "同语言的外挂字幕" });
    await sidecars.getByText("逐份查看").click();
    await expect(sidecars).toContainText("最后一句 56:52");
    await sidecars.getByRole("button", { name: /^只保留内封字幕/ }).click();
    await expect(sidecars).toContainText("现在只保留内封字幕");
    expect(decisions.pop()).toEqual({ action: "skip_sidecars" });

    await page.getByText("1 集有音轨没标语言，照常入库").click();
    await page.getByRole("button", { name: "核对音轨语言" }).click();
    const audio = page.getByRole("region", { name: "音轨语言" });
    await expect(audio).toContainText("文件标签：没有标明；Plex 识别为：英语");
    await audio.getByRole("button", { name: "试听 25:00" }).click();
    await expect(audio.locator("audio")).toHaveAttribute("src", /index=1&at=1500/);
    await audio.getByLabel("听到的语言").selectOption("ja");
    await audio.getByLabel("判断依据").fill("25 分钟处是日语");
    await audio.getByRole("button", { name: "记下" }).click();
    await expect(audio).toContainText("你听到的：日语，25 分钟处是日语");
    expect(decisions.pop()).toEqual({ key: "movie", index: 1, language: "ja", text: "25 分钟处是日语" });
  } finally {
    await request.delete(path).catch(() => {});
  }
});
