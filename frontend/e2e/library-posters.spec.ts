import { expect, test } from "./fixtures";
import { order, readiness } from "./libraryFixtures";

const work = { provider: "tmdb", kind: "tv", source_id: "900001" };
const keys = Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0"));

const shelf = [
  order("seen", "看完的整季", { readiness: readiness(true, "watched") }),
  order("half", "看到一半的整季", { source_tier: "web", readiness: readiness(true, "watching") }),
  order("loading", "下到三分之一", {
    lifecycle: "collecting",
    source_tier: null,
    report: { complete: false, issues: [] },
    progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
    download_progress: {
      count: 1,
      known: 1,
      finished: 0,
      completed_bytes: 33,
      total_bytes: 100,
      fraction: 0.33,
      statuses: ["downloading"],
    },
    readiness: readiness(false, null, "downloading"),
  }),
];

test("片库默认是海报墙：未就绪的排在前面说明卡在哪，可以切到列表并记住", async ({ page }) => {
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({ json: { items: shelf } });
  });
  await page.goto("/#/collections");
  await expect(page.getByText("3 部作品", { exact: true })).toBeVisible();
  await expect(page.locator(".download-card")).toHaveCount(0);
  await expect(page.getByRole("button", { name: /收藏/ })).toHaveCount(0);

  // 未就绪的单独一栏排在前面，海报上写着卡在哪一步和下载进度。
  const pending = page.getByRole("region", { name: "未就绪" });
  const loading = pending.getByRole("link", { name: /下到三分之一/ });
  await expect(pending.getByRole("link")).toHaveCount(1);
  await expect(loading).toHaveAttribute("href", "#/collections/loading");
  await expect(loading.locator(".poster-flag")).toHaveText("下载中33%");
  await expect(loading).toContainText("2026 · 12 集");
  await expect(loading.locator(".ready-badge")).toHaveCount(0);

  // 已就绪的不贴状态，片名后面也不再跟就绪标记，海报上只说片源和看到哪了；「Plex 就绪」只念给读屏。
  const ready = page.getByRole("region", { name: "已就绪" });
  await expect(ready.getByRole("link")).toHaveCount(2);
  const seen = ready.getByRole("link", { name: /^看完的整季/ });
  await expect(seen.locator(".poster-flag")).toHaveCount(0);
  await expect(seen.locator(".ready-badge")).toHaveCount(0);
  await expect(seen).toHaveAccessibleName(/Plex 就绪/);
  await expect(seen).not.toContainText("就绪");
  await expect(seen.locator(".lib-tier")).toHaveText("BD");
  // 和首页同一枚片源胶囊，放在海报右上角，不带对勾。
  await expect(seen.locator(".lib-tier")).toHaveClass(/source-pill source-pill-bd/);
  await expect(seen.locator(".lib-tier svg")).toHaveCount(0);
  const art = (await seen.locator(".poster-tile-art").boundingBox())!;
  const tier = (await seen.locator(".lib-tier").boundingBox())!;
  expect(art.x + art.width - (tier.x + tier.width)).toBeLessThan(12);
  expect(tier.y - art.y).toBeLessThan(12);
  // 看到哪了和首页一样，是海报右下角的一枚小标。
  const watched = seen.locator(".lib-watch");
  await expect(watched).toHaveText("已看完");
  await expect(watched).toHaveClass(/watch-chip/);
  const chip = (await watched.boundingBox())!;
  expect(art.x + art.width - (chip.x + chip.width)).toBeLessThan(12);
  expect(art.y + art.height - (chip.y + chip.height)).toBeLessThan(12);
  const half = ready.getByRole("link", { name: /看到一半的整季/ });
  await expect(half.locator(".lib-watch")).toHaveText("已看 5 集");

  // 筛选照常收窄；只剩一类时不再分栏。
  await page.getByRole("group", { name: "按观看进度筛选" }).getByRole("button", { name: /^在看/ }).click();
  await expect(page.locator(".lib-card")).toHaveCount(1);
  await expect(page.getByRole("heading", { name: /已就绪/ })).toHaveCount(0);
  await page.getByRole("group", { name: "按观看进度筛选" }).getByRole("button", { name: /^全部/ }).click();

  // 多选：海报整张可点；还在下载、没有源文件可清理的也能选，选了可以删除。
  await page.getByRole("button", { name: "多选", exact: true }).click();
  const bar = page.getByRole("region", { name: "多选", exact: true });
  await page.locator(".lib-card", { hasText: "下到三分之一" }).click();
  await expect(page.getByLabel("选择《下到三分之一》")).toBeChecked();
  await expect(bar).toContainText("已选 1 个片单");
  await expect(bar.getByRole("button", { name: "清理源文件" })).toBeDisabled();
  await expect(bar.getByRole("button", { name: "删除", exact: true })).toBeEnabled();
  await page.getByRole("button", { name: "退出多选" }).click();

  // 切到列表：还是原来那张带进度和操作的卡片；刷新后仍是列表。
  const views = page.getByRole("group", { name: "片库的看法" });
  await expect(views.getByRole("button", { name: "海报" })).toHaveAttribute("aria-pressed", "true");
  await views.getByRole("button", { name: "列表" }).click();
  await expect(page.locator(".lib-card")).toHaveCount(0);
  await expect(page.locator(".download-card")).toHaveCount(3);
  await expect(page.getByRole("button", { name: /收藏/ })).toHaveCount(0);
  await expect(
    page.locator(".download-card", { hasText: "下到三分之一" }).getByRole("progressbar", { name: "下载进度" }),
  ).toHaveAttribute("value", "33");
  await page.reload();
  await expect(page.locator(".download-card")).toHaveCount(3);
  // 列表里也一样：标记跟在片名后面，不再贴一枚「Plex 就绪」胶囊。
  const row = page.locator(".download-card", { hasText: "看完的整季" });
  await expect(row.getByRole("heading").getByRole("img", { name: "Plex 就绪" })).toBeVisible();
  await expect(row.locator(".pill", { hasText: "就绪" })).toHaveCount(0);
  await expect(
    page.locator(".download-card", { hasText: "下到三分之一" }).locator(".ready-badge"),
  ).toHaveCount(0);
  await page.getByRole("group", { name: "片库的看法" }).getByRole("button", { name: "海报" }).click();
  await expect(page.locator(".lib-card")).toHaveCount(3);
});

// 同一部作品的一季：片单按季建，海报墙上合成一张海报。
const season = (id: string, number: number, overrides: Record<string, unknown>) =>
  order(id, "分了三季的剧", {
    work: {
      provider: "tmdb",
      kind: "tv",
      source_id: "series",
      title: "分了三季的剧",
      original_title: "分了三季的剧",
      year: "2026",
    },
    targets: [{ key: `S0${number}E01`, season: number, episode: 1, title: "Ep 1" }],
    ...overrides,
  });

test("同一部作品的几季在海报墙上是一张海报，列表里还是一季一行", async ({ page }) => {
  const items = [
    // 接口按建片单的先后给，新的在前：第三季还在下载，前两季已经就绪。
    season("s3", 3, {
      lifecycle: "collecting",
      source_tier: "web",
      report: { complete: false, issues: [] },
      progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
      download_progress: {
        count: 1,
        known: 1,
        finished: 0,
        completed_bytes: 33,
        total_bytes: 100,
        fraction: 0.33,
        statuses: ["downloading"],
      },
      readiness: readiness(false, null, "downloading"),
    }),
    order("other", "只有一季的剧", { readiness: readiness(true, "unwatched") }),
    season("s2", 2, { readiness: readiness(true, "watching") }),
    season("s1", 1, { readiness: readiness(true, "watched") }),
  ];
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({ json: { items } });
  });
  await page.goto("/#/collections");
  // 四张片单，两部作品，两张海报。
  await expect(page.getByText("2 部作品", { exact: true })).toBeVisible();
  await expect(page.locator(".lib-card")).toHaveCount(2);

  // 有一季没就绪，这部作品就排在「未就绪」里；海报说的是那一季，点进去也是那一季。
  const pending = page.getByRole("region", { name: "未就绪" });
  const series = pending.getByRole("link", { name: /分了三季的剧/ });
  await expect(series).toHaveAttribute("href", "#/collections/s3");
  await expect(series.locator(".poster-flag")).toHaveText("S3 · 下载中33%");
  await expect(series).toHaveAccessibleName(/第 3 季 下载中 33%/);
  await expect(series.locator(".poster-tile-sub")).toHaveText("2026 · 3 季 · 36 集");
  await expect(series.locator(".lib-tier")).toHaveText("BD/WEB");
  await expect(series.locator(".lib-watch")).toHaveText("已看 17 集");
  // 底部压着状态条时，看到哪了挪到状态那行字上面，不叠在一起。
  const flagBox = (await series.locator(".poster-flag > span").boundingBox())!;
  const seriesChip = (await series.locator(".lib-watch").boundingBox())!;
  expect(seriesChip.y + seriesChip.height).toBeLessThanOrEqual(flagBox.y);
  await expect(series.locator(".ready-badge")).toHaveCount(0);
  await expect(page.getByRole("region", { name: "已就绪" }).getByRole("link")).toHaveCount(1);

  // 筛选之后只算筛出来的那几季：看完的只有第一季，按钮上数的是作品。
  const watch = page.getByRole("group", { name: "按观看进度筛选" });
  await expect(watch.getByRole("button", { name: /^全部/ })).toHaveText("全部2");
  await watch.getByRole("button", { name: /^已看完/ }).click();
  const seen = page.getByRole("link", { name: /分了三季的剧/ });
  await expect(seen).toHaveAttribute("href", "#/collections/s1");
  await expect(seen.locator(".poster-tile-sub")).toHaveText("2026 · 12 集");
  await expect(seen.locator(".poster-flag")).toHaveCount(0);
  await expect(seen.locator(".lib-watch")).toHaveText("已看完");
  await watch.getByRole("button", { name: /^全部/ }).click();

  // 多选：点一张海报，这部作品的几张片单一起选上，删除前逐张列出是哪一季。
  await page.getByRole("button", { name: "多选", exact: true }).click();
  await page.locator(".lib-card", { hasText: "分了三季的剧" }).click();
  await expect(page.getByLabel("选择《分了三季的剧》")).toBeChecked();
  await expect(page.getByRole("region", { name: "多选", exact: true })).toContainText("已选 3 个片单");
  await page.getByRole("button", { name: "删除", exact: true }).click();
  const confirm = page.getByRole("group", { name: "确认删除片单" });
  await expect(confirm.getByRole("listitem")).toHaveText([
    "《分了三季的剧》第 3 季",
    "《分了三季的剧》第 2 季",
    "《分了三季的剧》第 1 季",
  ]);
  await confirm.getByRole("button", { name: "取消", exact: true }).click();
  await page.locator(".lib-card", { hasText: "分了三季的剧" }).click();
  await expect(page.getByRole("region", { name: "多选", exact: true })).toContainText("已选 0 个片单");
  await page.getByRole("button", { name: "退出多选" }).click();

  // 列表里还是一张片单一行，每行说清是哪一季；筛选按钮改数片单。
  await page.getByRole("group", { name: "片库的看法" }).getByRole("button", { name: "列表" }).click();
  await expect(page.locator(".download-card")).toHaveCount(4);
  await expect(watch.getByRole("button", { name: /^全部/ })).toHaveText("全部4");
  await expect(page.locator(".download-card", { hasText: "第 3 季 · 12 集" })).toHaveCount(1);
  await expect(page.locator(".download-card", { hasText: "只有一季的剧" })).toContainText("2026 · 12 集 · TMDB");
});

test("片单页顶上可以在同一部作品的几季之间切换", async ({ page, request }) => {
  const create = async (picked: string[]) =>
    (
      await (
        await request.post("/api/collections", {
          data: { work_ref: work, keys: picked, policy: { text_only: true } },
        })
      ).json()
    ).id as string;
  const first = await create(keys);
  const second = await create(["S02E01", "S02E02"]);
  try {
    await page.goto("/#/collections");
    // 两季一张海报；都在等选片源，先说第一季。
    await expect(page.locator(".lib-card")).toHaveCount(1);
    const card = page.locator("a.lib-card");
    await expect(card).toHaveAttribute("href", "#/collections/" + first);
    await expect(card.locator(".poster-flag")).toHaveText("S1 · 待选片源");
    await expect(card.locator(".poster-tile-sub")).toContainText("2 季 · 14 集");
    await card.click();

    const seasons = page.getByRole("navigation", { name: "这部作品的片单" });
    await expect(seasons.getByRole("link")).toHaveText(["第 1 季", "第 2 季"]);
    await expect(seasons.getByRole("link", { name: "第 1 季" })).toHaveAttribute("aria-current", "page");
    await expect(page.locator(".hero-facts")).toContainText("第 1 季 · 12 集");
    await expect(page.locator(".hero-meta").getByRole("button", { name: /收藏/ })).toHaveCount(0);

    await seasons.getByRole("link", { name: "第 2 季" }).click();
    await expect(page).toHaveURL(new RegExp("#/collections/" + second + "$"));
    await expect(seasons.getByRole("link", { name: "第 2 季" })).toHaveAttribute("aria-current", "page");
    await expect(page.locator(".hero-facts")).toContainText("第 2 季 · 2 集");

    // 删掉一季，剩下的那张片单就没有可切换的了。
    expect((await request.delete("/api/collections/" + first)).ok()).toBe(true);
    await expect(seasons).toHaveCount(0);
  } finally {
    await request.delete("/api/collections/" + first);
    expect((await request.delete("/api/collections/" + second)).ok()).toBe(true);
  }
});

test("同一部作品的几季各用各的海报，标题样式可以只改其中一季", async ({ page, request }) => {
  const create = async (picked: string[]) =>
    (
      await (
        await request.post("/api/collections", {
          data: { work_ref: work, keys: picked, policy: { text_only: true } },
        })
      ).json()
    ).id as string;
  const artwork = async (season?: number) =>
    (
      await request.get(
        "/api/works/tmdb/tv/900001/artwork" + (season === undefined ? "" : "?season=" + season),
      )
    ).json();
  const first = await create(keys);
  const second = await create(["S02E01", "S02E02"]);
  try {
    await page.goto("/#/collections/" + first);
    const cover = page.locator(".collection-hero .cover img");
    // 元数据源没有第一季自己的海报：用整部作品的。
    await expect(cover).toHaveAttribute("src", /cover-1\.jpg$/);
    // 第二季另有一张主视觉。
    const seasons = page.getByRole("navigation", { name: "这部作品的片单" });
    await seasons.getByRole("link", { name: "第 2 季" }).click();
    await expect(cover).toHaveAttribute("src", /cover-5\.jpg$/);

    // 标题样式默认改整部作品；也可以只改这一季。
    await page.getByRole("button", { name: "标题样式" }).click();
    const dialog = page.getByRole("dialog", { name: "标题样式" });
    const scope = dialog.getByRole("group", { name: "选的样式用在哪里" });
    await expect(scope.getByRole("button", { name: "整部作品" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await scope.getByRole("button", { name: "只第 2 季" }).click();
    await dialog.getByRole("button", { name: "只用文字标题" }).click();
    await expect(dialog).toContainText("第 2 季的 Logo 是单独选的");
    expect(await artwork(2)).toMatchObject({ logo_mode: "text", own_logo: true });
    expect(await artwork(1)).toMatchObject({ logo_mode: "auto", own_logo: false });
    expect((await artwork()).logo_mode).toBe("auto");

    // 交还给整部作品。
    const back = dialog.getByRole("button", { name: "第 2 季改回跟着整部作品" });
    await back.click();
    await expect(back).toHaveCount(0);
    await expect(scope.getByRole("button", { name: "整部作品" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(await artwork(2)).toMatchObject({ logo_mode: "auto", own_logo: false });
    await dialog.getByRole("button", { name: "完成" }).click();

    // 只剩一张片单时不再按季区分，和片库的海报一样用整部作品的；标题样式里也没有那排选择。
    expect((await request.delete("/api/collections/" + first)).ok()).toBe(true);
    await expect(seasons).toHaveCount(0);
    await expect(cover).toHaveAttribute("src", /cover-1\.jpg$/);
    await page.getByRole("button", { name: "标题样式" }).click();
    await expect(dialog.getByRole("region", { name: "标题 Logo" })).toBeVisible();
    await expect(scope).toHaveCount(0);
  } finally {
    await request.put("/api/works/tmdb/tv/900001/artwork?season=2", {
      data: { logo_mode: "inherit", backdrop_url: "" },
    });
    await request.delete("/api/collections/" + first);
    expect((await request.delete("/api/collections/" + second)).ok()).toBe(true);
  }
});

test("番剧、剧场版、特别篇可以分开看，选过的类型下次还在", async ({ page }) => {
  const film = order("film", "一部剧场版", {
    library_root: "/movies",
    work: { provider: "tmdb", kind: "movie", source_id: "film", title: "一部剧场版", year: "2026" },
    targets: [{ key: "movie", season: null, episode: null, title: "一部剧场版" }],
    readiness: readiness(true, "watched"),
  });
  const items = [
    film,
    // 同一部剧：正片两季，另有一张只收特别篇（OVA 在元数据库里多半记在这里）的片单。
    season("sp", 0, { readiness: readiness(true, "unwatched") }),
    season("s2", 2, { source_tier: "web", readiness: readiness(true, "watching") }),
    season("s1", 1, { readiness: readiness(true, "watched") }),
    order("other", "只有一季的剧", { readiness: readiness(true, "unwatched") }),
  ];
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({ json: { items } });
  });
  await page.goto("/#/collections");
  const kinds = page.getByRole("group", { name: "按类型筛选" });
  // 海报墙里数的是作品：三部作品，其中那部剧在番剧和特别篇里各算一次。
  await expect(kinds.getByRole("button")).toHaveText([
    "全部3",
    "番剧2",
    "剧场版1",
    "特别篇 · OVA1",
  ]);
  await expect(page.locator(".lib-card")).toHaveCount(3);

  await kinds.getByRole("button", { name: /剧场版/ }).click();
  await expect(page.locator(".lib-card")).toHaveCount(1);
  await expect(page.getByRole("link", { name: /一部剧场版/ })).toBeVisible();
  // 其余几排按钮上的数字跟着只数剧场版。
  await expect(
    page.getByRole("group", { name: "按片源筛选" }).getByRole("button", { name: /^WEB/ }),
  ).toHaveText("WEB0");

  // 只看番剧时，那部剧的海报只代表正片两季；特别篇那张片单单独在「特别篇 · OVA」里。
  await kinds.getByRole("button", { name: /番剧/ }).click();
  await expect(page.locator(".lib-card")).toHaveCount(2);
  await expect(
    page.getByRole("link", { name: /分了三季的剧/ }).locator(".poster-tile-sub"),
  ).toHaveText("2026 · 2 季 · 24 集");
  await kinds.getByRole("button", { name: /特别篇/ }).click();
  await expect(page.locator(".lib-card")).toHaveCount(1);
  await expect(page.locator(".lib-card .poster-tile-sub")).toHaveText("2026 · 特别篇 · 12 集");

  // 选过的类型记在浏览器里；列表里一张片单一行，数字也跟着按片单数。
  await page.reload();
  await expect(kinds.getByRole("button", { name: /特别篇/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await kinds.getByRole("button", { name: /番剧/ }).click();
  await page.getByRole("group", { name: "片库的看法" }).getByRole("button", { name: "列表" }).click();
  await expect(kinds.getByRole("button", { name: /番剧/ })).toHaveText("番剧3");
  await expect(page.locator(".download-card")).toHaveCount(3);

  // 筛到什么都没有时，「重置筛选」把类型也放开。
  await page.getByRole("group", { name: "按片源筛选" }).getByRole("button", { name: /片源未知/ }).click();
  await page.getByRole("button", { name: "重置筛选" }).click();
  await expect(kinds.getByRole("button", { name: /全部/ })).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator(".download-card")).toHaveCount(5);

  // 记下的那一类已经没有片单（比如剧场版都删了）：当作全部，不会对着一面空墙。
  await kinds.getByRole("button", { name: /剧场版/ }).click();
  items.splice(0, 1);
  await page.reload();
  await expect(kinds.getByRole("button", { name: /全部/ })).toHaveAttribute("aria-pressed", "true");
  await expect(kinds.getByRole("button", { name: /剧场版/ })).toHaveCount(0);
  await expect(page.locator(".download-card")).toHaveCount(4);
});

test("真实片单出现在海报墙上，点海报进片单；订阅页不再读整个片库", async ({ page, request }) => {
  const reply = await request.post("/api/collections", {
    data: { work_ref: work, keys, policy: { text_only: true } },
  });
  const id = (await reply.json()).id;
  try {
    // 列表接口不带逐集明细，海报墙要的状态都在。
    const listed = (await (await request.get("/api/collections")).json()).items.find(
      (item: { id: string }) => item.id === id,
    );
    expect(listed.report.rows).toBeUndefined();
    expect(listed.awaiting_preview).toBe(false);
    expect(listed.readiness.total).toBe(12);

    await page.goto("/#/collections");
    const card = page.locator('a.lib-card[href="#/collections/' + id + '"]');
    await expect(card.locator(".poster-flag")).toHaveText("待选片源");
    await card.click();
    await expect(page.getByRole("button", { name: "去选片源" })).toBeVisible();

    const asked: string[] = [];
    page.on("request", (r) => {
      const path = new URL(r.url()).pathname;
      if (path.startsWith("/api/")) asked.push(path);
    });
    await page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "订阅" }).click();
    await expect(page.getByRole("button", { name: "打开片库" })).toBeVisible();
    await expect.poll(() => asked.filter((p) => p === "/api/tracking/dashboard").length).toBeGreaterThan(0);
    expect(asked).not.toContain("/api/collections");
    await expect(page.getByRole("region", { name: "下载与整理中" })).toHaveCount(0);
    await expect(page.locator(".download-card")).toHaveCount(0);
  } finally {
    expect((await request.delete("/api/collections/" + id)).ok()).toBe(true);
  }
});

test("已经能看、但还有问题要处理的作品放在未就绪", async ({ page }) => {
  // 库里有 WEB 版，新下的 BD 没对上：旧版照样能看，可这件事要人来处理。
  const film = order("film", "换碟的电影", {
    lifecycle: "collecting", readiness: readiness(true, "watched"),
    report: { complete: false, issues: [{ id: "x", code: "MAPPING_REQUIRED", message: "请确认" }] },
  });
  // 点名补的集到齐了、或者只剩没播出的：眼下没有要做的，不和未就绪的混在一起。
  const partly = (id: string, title: string, more: object) => order(id, title, {
    lifecycle: "collecting", download_progress: { count: 1, finished: 1, statuses: ["ready"] },
    readiness: { ...readiness(false, "unwatched"), done: false, stages: { ready: 11, waiting: 1 }, ...more },
    report: { complete: false, issues: [] },
  });
  const topped = partly("topped", "补齐的作品", { requested: { done: 2, total: 2, keys: [] } });
  const airing = partly("airing", "没播完的作品", { unaired: 1 });
  // 追更里刚播出、字幕组还没发的也只要等；订阅停了或者出错，等不来，仍要人看。
  const followed = (id: string, title: string, subscription: object) => ({
    ...partly(id, title, { stages: { library: 5, ready: 4, waiting: 3 }, unaired: 2, unreleased: 1 }),
    kind: "tracking", lifecycle: "tracking",
    subscription: { enabled: true, status: "active", last_error: "", ...subscription },
  });
  const subbing = followed("subbing", "等字幕组的作品", {});
  const halted = followed("halted", "暂停追更的作品", { enabled: false, status: "paused" });
  const broken = followed("broken", "订阅出错的作品", { last_error: "连不上" });
  await page.route("**/api/collections", (route) =>
    route.fulfill({ json: { items: [film, shelf[0], topped, airing, subbing, halted, broken] } }));
  await page.goto("/#/collections");
  const pending = page.getByRole("region", { name: "未就绪" });
  await expect(pending.getByRole("link")).toHaveCount(3);
  await expect(pending.getByRole("link", { name: /暂停追更的作品|订阅出错的作品/ })).toHaveCount(2);
  await expect(pending.getByRole("link", { name: /换碟的电影/ }).locator(".poster-flag.is-warn")).toHaveText("待处理");
  await expect(page.getByRole("region", { name: "已就绪" }).getByRole("link")).toHaveCount(1);
  await expect(page.getByRole("region", { name: "本次已补齐" }).getByRole("link", { name: /补齐的作品/ })).toHaveCount(1);
  await expect(page.getByRole("region", { name: "等待更新" }).getByRole("link", { name: /没播完的作品|等字幕组的作品/ })).toHaveCount(2);
});

test("当前集数已追平时，只有正常追更的作品列在等待更新", async ({ page }) => {
  // 停订前即使每一集都能看，后端也会保留 done=false。
  const caughtUp = (id: string, title: string, subscription: object | null) => order(id, title, {
    kind: "tracking", lifecycle: "tracking", subscription,
    readiness: { ...readiness(true, "unwatched"), done: false },
  });
  const active = { enabled: true, status: "active", last_error: "" };
  const items = [
    caughtUp("following", "正常追更", active),
    caughtUp("paused", "订阅暂停", { enabled: false, status: "paused" }),
    caughtUp("broken", "订阅异常", { ...active, last_error: "部分源异常" }),
    caughtUp("missing", "没有订阅", null),
  ];
  await page.route("**/api/collections", (route) => route.fulfill({ json: { items } }));
  await page.goto("/#/collections");
  const waiting = page.getByRole("region", { name: "等待更新" });
  await expect(waiting.getByRole("link", { name: /正常追更/ }).locator(".poster-flag")).toHaveText("追更中 12/12");
  const pending = page.getByRole("region", { name: "未就绪" });
  await expect(pending.getByRole("link", { name: /订阅暂停|订阅异常|没有订阅/ })).toHaveCount(3);
});

test("同一季后面单独播出的一段还没开始收，不拦着已经收齐的算就绪", async ({ page }) => {
  // 乱马½：元数据站把三季并成 36 集，收齐前 24 集、第三季还在播。
  const targets = Array.from({ length: 36 }, (_, i) => ({
    key: "S01E" + String(i + 1).padStart(2, "0"), season: 1, episode: i + 1,
  }));
  const show = order("ranma", "并成一季的作品", {
    lifecycle: "archived", targets, readiness: readiness(true, "unwatched"),
    progress: { total: 36, downloaded: 24, subtitled: 24, published: 24, waived: 0 },
    report: { complete: true, issues: [], later: targets.slice(24).map((t) => t.key) },
  });
  await page.route("**/api/collections", (route) =>
    route.fulfill({ json: { items: [show] } }));
  await page.goto("/#/collections");
  const card = page.getByRole("link", { name: /并成一季的作品/ });
  await expect(card).toContainText("24/36 集");
  await expect(card.locator(".poster-flag")).toHaveCount(0);
});

test("正片齐全仍有视频待核对时，片库提醒并把整部作品放在未就绪", async ({ page }) => {
  const review = (count: number) => ({
    complete: false, issues: [],
    scope_candidates: Array.from({ length: count }, (_, i) => ({ asset_id: "pack:" + i })),
  });
  const first = order("first", "分季作品", { readiness: readiness(true, "watched") });
  const second = order("second", "分季作品", {
    work: first.work, lifecycle: "collecting", readiness: readiness(true, "watching"),
    targets: [{ key: "S02E01", season: 2, episode: 1 }], report: review(33),
  });
  const gallery = order("gallery", "附带图集", {
    lifecycle: "collecting", readiness: readiness(true, null), report: review(1),
  });
  let resolved = false;
  await page.route("**/api/collections", (route) => route.fulfill({
    json: { items: resolved ? [first, shelf[0]] : [first, second, gallery, shelf[0]] },
  }));
  await page.goto("/#/collections");
  const reminder = page.getByRole("alert");
  await expect(reminder).toContainText("2 张片单有 34 个视频待核对");
  await expect(reminder.getByRole("link", { name: "去核对" })).toHaveAttribute("href", "#/collections/second");
  await reminder.getByRole("button", { name: "关闭核对提醒" }).click();
  const pending = page.getByRole("region", { name: "未就绪" });
  const show = pending.getByRole("link", { name: /分季作品/ });
  await expect(show).toHaveAttribute("href", "#/collections/second");
  await expect(show.locator(".poster-flag.is-warn")).toHaveText("S2 · 33 个视频待核对");
  await expect(pending.getByRole("link", { name: /附带图集/ })).toContainText("1 个视频待核对");
  await expect(page.getByRole("region", { name: "已就绪" }).getByRole("link")).toHaveCount(1);
  await page.getByRole("group", { name: "片库的看法" }).getByRole("button", { name: "列表" }).click();
  const row = page.locator(".download-card", { hasText: "附带图集" });
  await expect(row.locator(".ready-badge")).toHaveCount(0);
  await expect(row.getByRole("group", { name: "可播放集数 12/12" })).toBeVisible();
  await expect(row.locator(".pill-warn")).toHaveText("1 个视频待核对");
  await expect(reminder).toHaveCount(0);
  resolved = true;
  await expect(page.locator(".download-card")).toHaveCount(2);
  await expect(page.locator(".scope-reminder")).toHaveCount(0);
});

test("海报上的状态：下载完了不再画进度，就绪但有事要处理的和停止跟踪还缺集的都不算就绪", async ({ page }) => {
  const stages = (parts: Record<string, number>, done: boolean, plex: string) => ({
    ...readiness(false, null),
    done,
    ready: parts.ready || 0,
    settled: parts.ready || 0,
    stages: parts,
    plex,
  });
  const odd = [
    // 文件都下完、也入了库，只差字幕：下载进度一直是 100%。
    order("subs", "下完了在等字幕", {
      lifecycle: "collecting",
      report: { complete: false, issues: [] },
      progress: { total: 12, downloaded: 12, subtitled: 0, published: 12, waived: 0 },
      readiness: stages({ subtitle: 12 }, false, "listed"),
    }),
    // 每一集 Plex 都看得到，但还挂着一次失败。
    order("fault", "就绪但清理失败", {
      lifecycle: "aired",
      report: { complete: false, issues: [] },
      failure: "清理源文件失败",
      readiness: readiness(true, "watched"),
    }),
    // 停止跟踪时只到了 5 集，没连 Plex。
    order("stopped", "停止跟踪缺了集", {
      cancelled: true,
      lifecycle: "collecting",
      report: { complete: false, issues: [] },
      progress: { total: 12, downloaded: 5, subtitled: 5, published: 5, waived: 0 },
      readiness: stages({ ready: 5, waiting: 7 }, true, "off"),
    }),
  ];
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({ json: { items: [...odd, shelf[0]] } });
  });
  await page.goto("/#/collections");

  const pending = page.getByRole("region", { name: "未就绪" });
  const subs = pending.getByRole("link", { name: /下完了在等字幕/ });
  await expect(subs.locator(".poster-flag")).toHaveText("缺字幕 12 集");
  await expect(subs.locator(".poster-bar")).toHaveCount(0);
  const stopped = pending.getByRole("link", { name: /停止跟踪缺了集/ });
  await expect(stopped.locator(".poster-flag")).toHaveText("已停止跟踪");
  await expect(stopped.locator(".ready-badge")).toHaveCount(0);

  const ready = page.getByRole("region", { name: "已就绪" });
  await expect(ready.getByRole("link")).toHaveCount(1);
  const fault = pending.getByRole("link", { name: /就绪但清理失败/ });
  await expect(fault.locator(".ready-badge")).toHaveCount(0);
  await expect(fault.locator(".poster-flag.is-warn")).toHaveText("待处理");

  await page.getByRole("group", { name: "片库的看法" }).getByRole("button", { name: "列表" }).click();
  const row = page.locator(".download-card", { hasText: "就绪但清理失败" });
  await expect(row.getByRole("heading").getByRole("img", { name: "Plex 就绪" })).toBeVisible();
  await expect(row.locator(".pill", { hasText: "待处理" })).toBeVisible();
  await expect(
    page.locator(".download-card", { hasText: "停止跟踪缺了集" }).locator(".ready-badge"),
  ).toHaveCount(0);
});

test("删掉的片单，按浏览器的后退不会再画出来", async ({ page, request }) => {
  const reply = await request.post("/api/collections", {
    data: { work_ref: work, keys, policy: { text_only: true } },
  });
  const id = (await reply.json()).id;
  // 片单页每 2.5 秒重读一次片单：记下还没答复的读取。
  const flying = new Set<unknown>();
  page.on("request", (sent) => {
    if (new URL(sent.url()).pathname === "/api/collections/" + id) flying.add(sent);
  });
  page.on("requestfinished", (sent) => flying.delete(sent));
  page.on("requestfailed", (sent) => flying.delete(sent));
  await page.goto("/#/collections/" + id);
  await expect(page.getByRole("button", { name: "去选片源" })).toBeVisible();
  // 回到片库以后片单在别处被删掉：页面上次读到的结果还留在内存里。
  await page.goto("/#/collections");
  await expect(page.locator(".lib-card").first()).toBeVisible();
  // 离开片单页时如果正好有一次读取在路上，等它答复了再删：不然它在删除之前发出、
  // 后退之后才答复，页面会接上这次读取（见 keptGet），把删除前的片单当成刚读到的。
  // 那是另一回事，这条用例只管「后退后的第一次读取拿到 404」。
  await expect.poll(() => flying.size).toBe(0);
  expect((await request.delete("/api/collections/" + id)).ok()).toBe(true);
  await expect.poll(async () => (await request.get("/api/collections/" + id)).status()).toBe(404);

  await page.goBack();
  await expect(page.locator(".notice-error")).toBeVisible();
  await expect(page.getByRole("button", { name: "去选片源" })).toHaveCount(0);
});
