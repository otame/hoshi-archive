import { expect, test } from "./fixtures";

const work = { provider: "tmdb", kind: "tv", source_id: "900001" };
const keys = Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0"));

const readiness = (done: boolean, watch: string | null, stage = "ready") => ({
  done,
  total: 12,
  ready: done ? 12 : 0,
  settled: done ? 12 : 0,
  stages: done ? { ready: 12 } : { [stage]: 12 },
  plex: watch ? "listed" : "off",
  watch: watch
    ? { state: watch, watched: watch === "watched" ? 12 : 5, available: 12, next: null, last_viewed: 0 }
    : null,
  open_url: "",
  episodes: [],
});

const order = (id: string, title: string, overrides: Record<string, unknown>) => ({
  id,
  created: "2026-10-01T00:00:00Z",
  updated: "2026-10-01T00:00:00Z",
  library_root: "/tv",
  failure: null,
  state: "active",
  control_note: "",
  cancelled: false,
  kind: "archive",
  lifecycle: "archived",
  order: "aired",
  work: { provider: "tmdb", kind: "tv", source_id: id, title, original_title: title, year: "2026" },
  targets: [{ key: "S01E01", season: 1, episode: 1, title: "Ep 1" }],
  policy: {},
  decisions: {},
  report: { complete: true, issues: [] },
  progress: { total: 12, downloaded: 12, subtitled: 12, published: 12, waived: 0 },
  download_progress: {
    count: 1,
    known: 1,
    finished: 1,
    completed_bytes: 100,
    total_bytes: 100,
    fraction: 1,
    statuses: ["ready"],
  },
  subscription: null,
  source_tier: "bd",
  awaiting_preview: false,
  ...overrides,
});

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

test("片库默认是海报墙：还没就绪的排在前面说明卡在哪，可以切到列表并记住", async ({ page }) => {
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({ json: { items: shelf } });
  });
  await page.goto("/#/collections");
  await expect(page.getByText("3 部作品", { exact: true })).toBeVisible();
  await expect(page.locator(".download-card")).toHaveCount(0);

  // 还没就绪的单独一栏排在前面，海报上写着卡在哪一步和下载进度。
  const pending = page.getByRole("region", { name: "还没就绪" });
  const loading = pending.getByRole("link", { name: /下到三分之一/ });
  await expect(pending.getByRole("link")).toHaveCount(1);
  await expect(loading).toHaveAttribute("href", "#/collections/loading");
  await expect(loading.locator(".lib-flag")).toHaveText("下载中33%");
  await expect(loading).toContainText("2026 · 12 集");
  await expect(loading.locator(".ready-badge")).toHaveCount(0);

  // 已就绪的不贴状态，片名后面跟一个 Plex 配色的就绪标记，另外只说片源和看到哪了。
  const ready = page.getByRole("region", { name: "已就绪" });
  await expect(ready.getByRole("link")).toHaveCount(2);
  const seen = ready.getByRole("link", { name: /^看完的整季/ });
  await expect(seen.locator(".lib-flag")).toHaveCount(0);
  await expect(seen.locator(".lib-name .ready-badge.is-plex")).toBeVisible();
  await expect(seen).toHaveAccessibleName(/Plex 就绪/);
  await expect(seen).not.toContainText("就绪");
  // 片名再长，标记也不会被省略号吃掉：它紧跟在片名那一行后面。
  const badge = (await seen.locator(".ready-badge").boundingBox())!;
  const name = (await seen.locator(".lib-title").boundingBox())!;
  expect(badge.x).toBeGreaterThanOrEqual(name.x + name.width);
  expect(badge.x - (name.x + name.width)).toBeLessThan(8);
  expect(Math.abs(badge.y + badge.height / 2 - (name.y + name.height / 2))).toBeLessThan(4);
  await expect(seen.locator(".lib-tier")).toHaveText("BD");
  await expect(seen.locator(".lib-watch")).toHaveText("已看完");
  await expect(ready.getByRole("link", { name: /看到一半的整季/ })).toContainText("已看 5 集");

  // 筛选照常收窄；只剩一类时不再分栏。
  await page.getByRole("group", { name: "按观看进度筛选" }).getByRole("button", { name: /^在看/ }).click();
  await expect(page.locator(".lib-card")).toHaveCount(1);
  await expect(page.getByRole("heading", { name: /已就绪/ })).toHaveCount(0);
  await page.getByRole("group", { name: "按观看进度筛选" }).getByRole("button", { name: /^全部/ }).click();

  // 多选：海报整张可点，没有可清理源文件（演示模式也没有 115 加速）的选不了。
  await page.getByRole("button", { name: "多选", exact: true }).click();
  await expect(page.getByLabel("选择《下到三分之一》")).toBeDisabled();
  await page.locator(".lib-card", { hasText: "看完的整季" }).click();
  await expect(page.getByLabel("选择《看完的整季》")).toBeChecked();
  await expect(page.getByRole("region", { name: "多选", exact: true })).toContainText("已选 1 个片单");
  await page.getByRole("button", { name: "退出多选" }).click();

  // 切到列表：还是原来那张带进度和操作的卡片；刷新后仍是列表。
  const views = page.getByRole("group", { name: "片库的看法" });
  await expect(views.getByRole("button", { name: "海报" })).toHaveAttribute("aria-pressed", "true");
  await views.getByRole("button", { name: "列表" }).click();
  await expect(page.locator(".lib-card")).toHaveCount(0);
  await expect(page.locator(".download-card")).toHaveCount(3);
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
    await expect(card.locator(".lib-flag")).toHaveText("等待选择片源");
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
  } finally {
    expect((await request.delete("/api/collections/" + id)).ok()).toBe(true);
  }
});

test("海报上的状态：下载完了不再画进度，就绪但有事要处理的仍有提示，停止跟踪还缺集的不算就绪", async ({ page }) => {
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
    await route.fulfill({ json: { items: odd } });
  });
  await page.goto("/#/collections");

  const pending = page.getByRole("region", { name: "还没就绪" });
  const subs = pending.getByRole("link", { name: /下完了在等字幕/ });
  await expect(subs.locator(".lib-flag")).toHaveText("缺字幕 12 集");
  await expect(subs.locator(".lib-bar")).toHaveCount(0);
  const stopped = pending.getByRole("link", { name: /停止跟踪缺了集/ });
  await expect(stopped.locator(".lib-flag")).toHaveText("已停止跟踪");
  await expect(stopped.locator(".ready-badge")).toHaveCount(0);

  const ready = page.getByRole("region", { name: "已就绪" });
  await expect(ready.getByRole("link")).toHaveCount(1);
  const fault = ready.getByRole("link", { name: /就绪但清理失败/ });
  await expect(fault.locator(".ready-badge.is-plex")).toBeVisible();
  await expect(fault.locator(".lib-flag.is-warn")).toHaveText("待处理");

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
