import { expect, test, type APIRequestContext, type Page, libraryAsList } from "./fixtures";

async function orderWithDownload(
  request: APIRequestContext,
  work: Record<string, string>,
  keys: string[],
  policy: Record<string, boolean>,
  type: string,
) {
  const created = await request.post("/api/collections", {
    data: { work_ref: work, keys, policy },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const task = await created.json();
  const path = "/api/collections/" + task.id;
  const searched = await request.post(path + "/searches", {
    data: { sources: ["nyaa"] },
  });
  expect(searched.ok(), await searched.text()).toBeTruthy();
  const search = await searched.json();
  const release = search.items.find((i: { type: string }) => i.type === type);
  expect(
    (await request.post(path + "/transfers", { data: { release_id: release.id } })).ok(),
  ).toBeTruthy();
  return task.id as string;
}

function card(page: Page, id: string) {
  return page
    .locator(".download-card")
    .filter({ has: page.locator('a[href="#/collections/' + id + '"]') });
}

async function statuses(request: APIRequestContext, id: string) {
  const order = await (await request.get("/api/collections/" + id)).json();
  return order.download_progress.statuses as string[];
}

const movie = { provider: "tmdb", kind: "movie", source_id: "900002" };

test("进行中的片单可以预览并清理下载源文件", async ({ page, request }) => {
  await libraryAsList(page);
  const id = await orderWithDownload(
    request,
    movie,
    ["movie"],
    { preview: true, text_only: true },
    "bdrip",
  );
  try {
    await page.goto("/#/collections");
    const row = card(page, id);
    await expect(row.getByRole("progressbar", { name: "下载进度" })).toHaveAttribute(
      "value",
      "100",
    );
    await row.getByRole("button", { name: "清理源文件", exact: true }).click();
    const confirm = row.getByRole("group", { name: "确认清理源文件" });
    await expect(confirm).toContainText(/将从下载器移除 1 个任务并停止做种，删除其中 \d+ 个下载文件/);
    // Nothing was published in this preview-only order, so the videos are named.
    await expect(confirm).toContainText("没有入库记录");
    await confirm.getByRole("button", { name: "取消", exact: true }).click();
    await expect(confirm).toHaveCount(0);
    expect(await statuses(request, id)).not.toContain("retired");

    await row.getByRole("button", { name: "清理源文件", exact: true }).click();
    await confirm.getByRole("button", { name: "确认清理", exact: true }).click();
    await expect(
      page.getByRole("status").filter({ hasText: /已清理 \d+ 个下载源文件/ }),
    ).toBeVisible();
    await expect(row.getByRole("button", { name: "清理源文件", exact: true })).toHaveCount(0);
    expect(await statuses(request, id)).toEqual(["retired"]);
  } finally {
    await request.delete("/api/collections/" + id).catch(() => {});
  }
});

async function ready(request: APIRequestContext, id: string) {
  const order = await (await request.get("/api/collections/" + id)).json();
  return Boolean(order.readiness?.done);
}

test("自动清理中止后不再催着核对清单，有问题的下载仍会提示", async ({ page, request }) => {
  const id = await orderWithDownload(request, movie, ["movie"], { strict_simplified: true }, "web");
  const message = "自动清理已停止，已保留剩余源文件，请人工核对后点「清理源文件」";
  let failing = false;
  let cleanup = "pending";
  let plex = "off";
  try {
    await expect.poll(() => ready(request, id), { timeout: 30000 }).toBe(true);
    await page.route("**/api/collections/" + id, async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      const response = await route.fetch();
      const body = await response.json();
      const [transfer] = body.report.transfers;
      Object.assign(transfer, {
        status: "blocked",
        message: failing ? "请检查下载器中的任务状态" : message,
      });
      body.report.source_cleanup = { status: cleanup, message, files: 0, bytes: 0 };
      body.report.fonts = {
        files: 3, problems: [], collected: 1, duplicates: 2, directory: "字体目录不可写",
        packages: [{ relative: "Fonts.7z", transfer_id: transfer.id, status: "failed", reason: "压缩包已损坏", fonts: 0, duplicates: 0 }],
      };
      body.readiness.plex = plex;
      await route.fulfill({ response, json: body });
    });
    const prompt = page.getByText("下载任务需要核对文件清单或状态。");
    await page.goto("/#/collections/" + id);
    // 每一集都就绪了：不再说还在等 Plex 扫描。会自己重试的清理不贴标签，原因写在说明里。
    await expect(page.locator(".ready-line")).toHaveText("已就绪");
    await expect(page.locator(".hero-meta .pill")).toHaveCount(0);
    await expect(page.locator(".collection-notes")).toContainText("自动清理已停止");
    // 要人处理的才贴，连没连 Plex 都一样。
    cleanup = "protected";
    await expect(page.locator(".hero-meta .pill")).toHaveText("源文件待处理");
    plex = "listed";
    await expect(page.locator(".ready-line")).toHaveText("Plex 就绪");
    await expect(page.locator(".hero-meta .pill")).toHaveText("源文件待处理");
    await expect(page.locator("main").getByText(/Plex 扫描/)).toHaveCount(0);
    await expect(page.locator(".collection-notes")).toContainText("自动清理已停止");
    await expect(page.getByRole("button", { name: "清理源文件", exact: true })).toBeVisible();
    await expect(prompt).toHaveCount(0);
    // 没收集到的字体包写明是哪个、为什么、目录怎么了，可以就地重试。
    const fonts = page.getByRole("group", { name: "字体收集" });
    await expect(fonts).toContainText("字体目录不可写");
    await expect(fonts).toContainText("Fonts.7z · 未能收集：压缩包已损坏");
    await expect(page.locator(".collection-notes")).toContainText("3 个字体已在字体目录中，另有 2 个内容重复");
    const retried = page.waitForRequest((r) => r.url().endsWith(id + "/retry") && r.method() === "POST");
    await fonts.getByRole("button", { name: "重试收集字体" }).click();
    await retried;
    // 从说明里直接看是哪些文件、为什么留着，不用先去找清理按钮。
    await page.route("**/api/source-cleanup/preview", (route) => route.fulfill({ json: {
      token: "t", transfers: 1, files: 3, bytes: 3072, shared_bytes: 2048, free_bytes: 1024, font_root: true,
      items: [{
        id, title: "样片", skipped: [], clean: 1, ready: 1, files: 3, bytes: 3072, unlinked: ["MV.mkv"],
        unlinked_count: 1, fonts: 2, kept: 1,
        font_packages: [
          { name: "Sub.ass.fonts.zip", title: "样片", status: "collected", reason: "", fonts: 4, duplicates: 0 },
          { name: "Fonts.7z", title: "样片", status: "failed", reason: "压缩包已损坏", fonts: 0, duplicates: 0 },
        ], seeding: 0, published: { done: 1, total: 1 },
        protected: [
          { name: "SPs/MV.mkv", bytes: 1024, reason: "没有入库记录" },
          { name: "别的.txt", bytes: null, reason: "不在下载清单里" },
        ],
      }],
    } }));
    await page.getByRole("button", { name: "查看受保护的文件" }).click();
    const guarded = page.getByRole("group", { name: "确认清理源文件" });
    await expect(guarded).toContainText("已入库 1/1 · 待清理 1 个下载任务 · 都已停止做种 · 已清理 1 个");
    await expect(guarded).toContainText("预计释放 1 KiB");
    await expect(guarded).toContainText("1 个字体文件或字体包会先确认收进字体目录，再删除");
    await expect(guarded.getByRole("list", { name: "保留的字体包" })).toHaveText("Fonts.7z · 未能收集：压缩包已损坏");
    await guarded.getByText("没有入库或会保留的文件（2）").click();
    await expect(guarded.locator(".cleanup-files")).toContainText("SPs/MV.mkv 1 KiB · 没有入库记录");
    await guarded.getByRole("button", { name: "取消" }).click();
    failing = true;
    await page.reload();
    await expect(prompt).toBeVisible();
  } finally {
    await request.delete("/api/collections/" + id).catch(() => {});
  }
});

test("片库里多选几张片单后一起清理源文件", async ({ page, request }) => {
  await libraryAsList(page);
  // 两部电影均自动入库，随后一起清理下载源。
  const first = await orderWithDownload(request, movie, ["movie"], { strict_simplified: true }, "web");
  const second = await orderWithDownload(
    request,
    { provider: "tvdb", kind: "movie", source_id: "810002" },
    ["movie"],
    {},
    "bdrip",
  );
  try {
    for (const id of [first, second]) {
      await expect.poll(() => ready(request, id), { timeout: 30000 }).toBe(true);
    }
    await page.goto("/#/collections");
    for (const id of [first, second]) {
      await expect(card(page, id).getByRole("group", { name: "已就绪 1/1" })).toBeVisible();
    }
    await page.getByRole("button", { name: "多选", exact: true }).click();
    const bar = page.getByRole("region", { name: "多选", exact: true });
    await expect(bar).toContainText("已选 0 个片单");
    await expect(bar.getByRole("button", { name: "清理源文件" })).toBeDisabled();
    await card(page, first).getByRole("checkbox").check();
    await card(page, second).getByRole("checkbox").check();
    await expect(bar).toContainText("已选 2 个片单");
    await bar.getByRole("button", { name: "清理源文件" }).click();
    const confirm = bar.getByRole("group", { name: "确认清理源文件" });
    await expect(confirm).toContainText("清理 2 个片单的下载源文件？");
    await expect(confirm).toContainText("将从下载器移除 2 个任务");
    await confirm.getByRole("button", { name: "确认清理", exact: true }).click();
    await expect(page.getByRole("status").filter({ hasText: /已清理 \d+ 个下载源文件/ })).toBeVisible();
    await expect(bar).toHaveCount(0);
    await expect(page.getByRole("button", { name: "多选", exact: true })).toBeVisible();
    expect(await statuses(request, first)).toEqual(["retired"]);
    expect(await statuses(request, second)).toEqual(["retired"]);
    // 源文件清掉了，入库的文件还在：片单仍然是就绪的。
    expect(await ready(request, first)).toBe(true);
  } finally {
    for (const id of [first, second]) {
      await request.delete("/api/collections/" + id).catch(() => {});
    }
  }
});

// 片库列表里的一张假片单：done 表示已就绪。
const order = (
  id: string,
  title: string,
  done: boolean,
  progress: Record<string, unknown>,
) => ({
  id,
  created: "2026-10-01T00:00:00Z",
  updated: "2026-10-01T00:00:00Z",
  library_root: "/tv",
  failure: null,
  state: "active",
  control_note: "",
  cancelled: false,
  kind: "archive",
  lifecycle: "collecting",
  order: "aired",
  work: { provider: "tmdb", kind: "tv", source_id: id, title, original_title: title, year: "2026" },
  targets: [{ key: "S01E01", season: 1, episode: 1, title: "Ep 1" }],
  policy: {},
  decisions: {},
  report: { complete: false, rows: [], issues: [] },
  progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
  download_progress: { count: 1, known: 1, completed_bytes: 40, total_bytes: 100, ...progress },
  subscription: null,
  source_tier: null,
  readiness: {
    done,
    total: 1,
    ready: done ? 1 : 0,
    settled: done ? 1 : 0,
    stages: done ? { ready: 1 } : { downloading: 1 },
    plex: "off",
    watch: null,
    open_url: "",
    episodes: [{ key: "S01E01", stage: done ? "ready" : "downloading", watched: false, progress: 0 }],
  },
});

test("还在下载的片单不提供清理源文件", async ({ page }) => {
  await libraryAsList(page);
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: {
        items: [
          order("busy", "正在下载的整季", false, {
            fraction: 0.4,
            finished: 0,
            statuses: ["downloading"],
          }),
          order("done", "已经下完的整季", true, {
            completed_bytes: 100,
            fraction: 1,
            finished: 1,
            statuses: ["ready"],
          }),
          order("clean", "源文件清理过的整季", true, {
            completed_bytes: 100,
            fraction: 1,
            finished: 0,
            statuses: ["retired"],
          }),
        ],
      },
    });
  });
  await page.goto("/#/collections");
  const busy = card(page, "busy");
  await expect(busy.getByRole("button", { name: "暂停", exact: true })).toBeVisible();
  await expect(busy.getByRole("button", { name: "清理源文件", exact: true })).toHaveCount(0);
  await expect(busy.getByRole("group", { name: "已就绪 0/1" })).toContainText("下载中");
  const done = card(page, "done");
  const clean = card(page, "clean");
  // 「多选」和筛选条在同一行，靠右，上下对齐，不再一高一低。
  // 两者在同一帧里量：页面入场时整页还在上滑，分两次量会差几个像素。
  await expect(page.getByRole("button", { name: "多选", exact: true })).toBeVisible();
  const [sources, pick] = await page.evaluate(() =>
    ['[aria-label="按片源筛选"]', ".collections-tools > button"].map((selector) => {
      const box = document.querySelector(selector)!.getBoundingClientRect();
      return { left: box.left, middle: Math.round(box.top + box.height / 2) };
    }),
  );
  expect(pick.middle).toBe(sources.middle);
  expect(pick.left).toBeGreaterThan(sources.left);
  await expect(done.getByRole("button", { name: "清理源文件", exact: true })).toBeVisible();
  await expect(clean.getByRole("button", { name: "清理源文件", exact: true })).toHaveCount(0);

  await page.getByRole("button", { name: "多选", exact: true }).click();
  // 都能选，但只选了没有源文件的片单时不能清理。
  const bar = page.getByRole("region", { name: "多选", exact: true });
  await busy.getByRole("checkbox").check();
  await clean.getByRole("checkbox").check();
  await expect(bar).toContainText("已选 2 个片单");
  await expect(bar.getByRole("button", { name: "清理源文件" })).toBeDisabled();
  await done.getByRole("checkbox").check();
  await expect(bar.getByRole("button", { name: "清理源文件" })).toBeEnabled();
});

test("多选清理期间另一个下载完成，不扩大清理范围也不清空勾选的唯一副本", async ({ page }) => {
  await libraryAsList(page);
  let finished = false;
  const complete = { completed_bytes: 100, fraction: 1, finished: 1, statuses: ["ready"] };
  await page.route("**/api/collections", (route) => route.fulfill({ json: { items: [
    order("a", "虚构剧集甲", true, complete),
    order("b", "虚构剧集乙", finished, finished ? complete : {
      fraction: 0.4, finished: 0, statuses: ["downloading"],
    }),
  ] } }));
  await page.route("**/api/source-cleanup/preview", (route) => {
    const ids: string[] = route.request().postDataJSON().ids;
    return route.fulfill({ json: {
      token: ids.join("-"), transfers: ids.length, files: 3, bytes: 100, free_bytes: 100,
      items: ids.map(id => ({ id, title: id, ready: 1, protected: id === "a" ? [
        { id: "only", name: "特典.mkv", bytes: 50, only: true, reason: "没有入库记录" },
      ] : [] })),
    } });
  });
  await page.route("**/api/source-cleanup", (route) => route.fulfill({ json: {
    transfers: 0, failed: 1, files: 1, bytes: 24, free_bytes: 24,
    items: [{ errors: [{ reason: "目录暂时不可写" }] }],
  } }));
  await page.clock.install();
  await page.goto("/#/collections");
  await page.getByRole("button", { name: "多选", exact: true }).click();
  const bar = page.getByRole("region", { name: "多选" });
  await bar.getByRole("button", { name: "全选" }).click();
  await bar.getByRole("button", { name: "清理源文件" }).click();
  await bar.locator("summary").click();
  const keep = bar.getByLabel("保留 特典.mkv");
  await keep.check();
  finished = true;
  await page.clock.fastForward(3500);
  await expect(card(page, "b")).toContainText("已就绪");
  await expect(keep).toBeChecked();
  await expect(bar).toContainText("不在本次清理范围");
  const sent = page.waitForRequest("**/api/source-cleanup");
  await bar.getByRole("button", { name: "确认清理" }).click();
  expect((await sent).postDataJSON()).toEqual({ ids: ["a"], token: "a", keep: ["only"] });
  await expect(page.getByText(/已清理 1 个下载源文件.*1 个下载任务未能清理：目录暂时不可写/)).toBeVisible();
});

test("连上 OpenList 后，多选可以把还在下载的片单一起交给 115 加速", async ({ page }) => {
  await libraryAsList(page);
  let openlistReads = 0;
  await page.route("**/api/openlist", (route) => {
    openlistReads++;
    return route.fulfill({ json: { connected: true } });
  });
  const downloading = { fraction: 0.4, finished: 0, accelerable: 1, statuses: ["downloading"] };
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: {
        items: [
          order("busy", "正在下载的整季", false, downloading),
          order("episode", "正在下载的单集", false, downloading),
          { ...order("paused", "暂停的片单", false, downloading), state: "paused" },
          { ...order("cancelled", "停止跟踪的片单", false, downloading), cancelled: true },
          order("slow", "私种下载中", false, { fraction: 0.2, finished: 0, statuses: ["downloading"] }),
          order("done", "已经下完的整季", true, {
            completed_bytes: 100,
            fraction: 1,
            finished: 1,
            statuses: ["ready"],
          }),
        ],
      },
    });
  });
  let previewed: unknown = null;
  await page.route("**/api/source-cleanup/preview", async (route) => {
    previewed = route.request().postDataJSON();
    await route.fulfill({ json: { items: [], transfers: 0, files: 0, bytes: 0, token: "" } });
  });
  let sent: unknown = null;
  await page.route("**/api/cloud-boost", async (route) => {
    sent = route.request().postDataJSON();
    await route.fulfill({
      status: 202,
      json: { boosted: 2, skipped: [] },
    });
  });
  await page.goto("/#/collections");
  await expect(page.getByRole("button", { name: "115 加速", exact: true })).toHaveCount(2);
  await page.getByRole("button", { name: "多选", exact: true }).click();
  const bar = page.getByRole("region", { name: "多选", exact: true });
  for (const id of ["slow", "paused", "cancelled"]) {
    await card(page, id).getByRole("checkbox").check();
  }
  await expect(bar.getByRole("button", { name: "115 加速" })).toBeDisabled();
  await bar.getByRole("button", { name: "全选" }).click();
  await expect(bar).toContainText("已选 6 个片单");
  // 两样操作各管各的：加速只发还在下载的，清理只算已下完的。
  await bar.getByRole("button", { name: "清理源文件" }).click();
  await expect(bar.getByRole("group", { name: "确认清理源文件" })).toContainText("没有可清理的源文件");
  expect(previewed).toEqual({ ids: ["done"] });
  await bar.getByRole("button", { name: "关闭" }).click();
  await bar.getByRole("button", { name: "115 加速" }).click();
  await expect(page.getByRole("status").filter({ hasText: "已开始用 115 加速 2 个下载任务" })).toBeVisible();
  expect(sent).toEqual({ ids: ["busy", "episode"] });
  await expect(bar).toHaveCount(0);
  expect(openlistReads).toBe(1);
});

test("OpenList 暂时不可用时，片库自动重试并恢复多选和单条加速", async ({ page }) => {
  await libraryAsList(page);
  const downloading = { fraction: 0.4, finished: 0, accelerable: 1, statuses: ["downloading"] };
  await page.route("**/api/collections", (route) =>
    route.fulfill({ json: { items: [order("busy", "下载中的整季", false, downloading)] } }),
  );
  let reads = 0;
  // 先检查失败时的多选状态，再放行重试，避免慢机器上重试先于点击完成。
  let recover = () => {};
  const recovered = new Promise<void>((resolve) => (recover = resolve));
  await page.route("**/api/openlist", async (route) => {
    if (++reads === 1) return route.fulfill({ status: 503, json: { detail: "服务暂时不可用" } });
    await recovered;
    return route.fulfill({ json: { connected: true } });
  });
  const failed = page.waitForResponse("**/api/openlist");
  await page.goto("/#/collections");
  expect((await failed).status()).toBe(503);
  await page.getByRole("button", { name: "多选", exact: true }).click();
  await card(page, "busy").getByRole("checkbox").check();
  const bar = page.getByRole("region", { name: "多选", exact: true });
  await expect(bar).toContainText("已选 1 个片单");
  await expect(bar.getByRole("button", { name: "115 加速" })).toHaveCount(0);
  recover();
  await expect(bar.getByRole("button", { name: "115 加速" })).toBeEnabled();
  await bar.getByRole("button", { name: "取消", exact: true }).click();
  await expect(card(page, "busy").getByRole("button", { name: "115 加速" })).toBeVisible();
  expect(reads).toBe(2);
});
