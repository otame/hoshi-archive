import { expect, test, libraryAsList } from "./fixtures";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";

test("连接 Plex 后按实际季度标记海报，并筛选已下载和未下载", async ({ page, request }) => {
  const server = createServer((req, res) => {
    const url = new URL(req.url!, "http://127.0.0.1");
    if (req.headers["x-plex-token"] !== "local-only-test") {
      res.writeHead(401).end();
      return;
    }
    const media = [{ Part: [{ id: 1 }] }];
    const body = url.pathname === "/library/sections"
      ? { size: 1, Directory: [{ type: "show", key: "1" }] }
      : url.searchParams.get("type") === "2"
        ? { size: 1, Metadata: [{ ratingKey: "1", title: "归档别名", Guid: [{id: "tmdb://900001"}] }] }
        : { size: 1, Metadata: [{ ratingKey: "7", grandparentRatingKey: "1", parentIndex: 1, index: 7, Media: media }] };
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ MediaContainer: body }));
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    await page.goto("/#/settings");
    await page.getByRole("button", { name: "媒体服务器", exact: true }).click();
    await page.getByLabel("Plex 服务器地址", { exact: true }).fill("http://127.0.0.1:" + (server.address() as AddressInfo).port);
    await page.getByLabel("Plex 访问令牌", { exact: true }).fill("local-only-test");
    await page.getByRole("button", { name: "测试 Plex 连接" }).click();
    await expect(page.getByText("Plex 连接成功，可读取 1 个电影和剧集库")).toBeVisible();
    await page.getByRole("button", { name: "保存设置" }).click();
    await expect(page.getByRole("heading", { name: "媒体库索引与同步" })).toBeVisible();
    await expect(page.locator("#settings-panel-connection .pill")).toHaveText("已验证");
    await expect(page.getByText(/上次同步.*1 部作品.*1 集剧集/)).toBeVisible();
    await page.getByRole("link", { name: "首页", exact: true }).click();
    await page.getByRole("button", { name: /^筛选条件/ }).click();
    await page.getByLabel("年份", { exact: true }).selectOption("2023");
    await page.getByRole("button", { name: "全年", exact: true }).click();
    await page.getByLabel("Plex 下载状态").selectOption("yes");
    await expect(page.locator(".wall-posters .poster h3")).toHaveText(["轨道来信", "星轨档案"]);
    // 刚同步、还认不出片源的季不贴片源胶囊，只告诉读屏已经在 Plex 里。
    await expect(page.locator(".wall-posters .sr-only", {hasText: "Plex 已下载本季度 1 集"})).toHaveCount(2);
    await expect(page.locator(".plex-check")).toHaveCount(0);
    await page.getByLabel("Plex 下载状态").selectOption("no");
    await expect(page.locator(".wall-posters .poster h3")).toHaveText(["星路观察局"]);
    await expect(page.locator(".plex-check")).toHaveCount(0);
  } finally {
    await request.put("/api/settings", {data:{plex_url:"", plex_token:""}});
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
});

test("Plex 的观看进度显示在海报和片单上，Webhook 通知后几秒内更新", async ({ page, request }) => {
  await libraryAsList(page);
  const machine = "e2e0machine0identifier0000000000000000001";
  const episode = (n: number, seen: Record<string, number> = {}) => ({
    ratingKey: String(100 + n),
    grandparentRatingKey: "1",
    parentIndex: 1,
    index: n,
    duration: 1_440_000,
    Media: [{ Part: [{ id: n, file: `/tv/Show/S01E0${n}.mkv` }] }],
    ...seen,
  });
  const episodes = [
    episode(7, { viewCount: 1, lastViewedAt: 1_700_000_000 }),
    episode(8, { viewOffset: 360_000, lastViewedAt: 1_700_000_500 }),
    episode(9),
  ];
  const server = createServer((req, res) => {
    const url = new URL(req.url!, "http://127.0.0.1");
    if (req.headers["x-plex-token"] !== "local-only-test") {
      res.writeHead(401).end();
      return;
    }
    let body: Record<string, unknown>;
    if (url.pathname === "/identity") body = { machineIdentifier: machine };
    else if (url.pathname === "/library/sections")
      body = { size: 1, Directory: [{ type: "show", key: "1" }] };
    else if (url.pathname.startsWith("/library/metadata/")) {
      const wanted = url.pathname.split("/").pop()!.split(",");
      const rows = episodes.filter((e) => wanted.includes(e.ratingKey));
      body = { size: rows.length, Metadata: rows };
    } else if (url.searchParams.get("type") === "2")
      body = { size: 1, Metadata: [{ ratingKey: "1", title: "归档别名", Guid: [{ id: "tmdb://900001" }] }] };
    else body = { size: episodes.length, Metadata: episodes };
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ MediaContainer: body }));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const plexUrl = "http://127.0.0.1:" + (server.address() as AddressInfo).port;
  const synced = () =>
    expect
      .poll(async () => {
        const status = await (await request.get("/api/plex/status")).json();
        return !status.syncing && status.state;
      })
      .toBe("ready");
  let cid = "";
  try {
    // 一张整季片单：文件都入库了，Plex 里目前只扫到 7、8、9 三集。
    const created = await request.post("/api/collections", {
      data: {
        work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
        keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")),
        policy: {},
      },
    });
    cid = (await created.json()).id;
    const path = "/api/collections/" + cid;
    const found = await (await request.post(path + "/searches", { data: { sources: ["nyaa"] } })).json();
    const release = found.items.find((i: { type: string }) => i.type === "bdrip");
    expect((await request.post(path + "/transfers", { data: { release_id: release.id } })).ok()).toBeTruthy();
    await expect
      .poll(async () => (await (await request.get(path)).json()).progress.published, { timeout: 30000 })
      .toBe(12);

    expect((await request.put("/api/settings", { data: { plex_url: plexUrl, plex_token: "local-only-test" } })).ok()).toBeTruthy();
    await request.post("/api/plex/sync");
    await synced();

    // 详情页：文件都入库了，但 Plex 还没扫到的集不算就绪；看到哪一集也写在上面。
    await page.goto("/#/collections/" + cid);
    const summary = page.locator(".collection-ready");
    await expect(summary.getByRole("group", { name: "Plex 就绪 3/12" })).toContainText(
      /等 Plex 扫描 [89] 集/,
    );
    await expect(summary).toContainText("已看 1 集 · S01E08 看到 25%");
    // 观看进度只写字，不带眼睛图标。
    await expect(summary.locator(".icon-eye")).toHaveCount(0);
    // 链接打开的是这部作品在 Plex 里的页面，从哪一集接着看由 Plex 自己决定。
    const open = (ratingKey: string) =>
      `https://app.plex.tv/desktop/#!/server/${machine}/details?key=%2Flibrary%2Fmetadata%2F${ratingKey}`;
    const toPlex = summary.getByRole("link", { name: "在 Plex 中打开" });
    await expect(toPlex).toHaveAttribute("href", open("1"));
    // 逐集标出：已看、看到一半、还在等 Plex。
    await expect(page.getByRole("button", { name: /S01E07/ })).toContainText("已看");
    await expect(page.getByRole("button", { name: /S01E08/ })).toContainText("看到 25%");
    await expect(page.getByRole("button", { name: /S01E02/ })).toContainText("等 Plex 扫描");
    // 已入库的集不再重复写「已下载」；Plex 扫到的集也不说还在等扫描。
    await expect(page.getByRole("button", { name: /S01E07/ })).toContainText("已入库");
    await expect(page.getByRole("button", { name: /S01E07/ })).not.toContainText(/已下载|Plex 扫描/);

    // 设置页给出 Webhook 地址。
    await page.goto("/#/settings");
    await page.getByRole("button", { name: "媒体服务器", exact: true }).click();
    const hook = page.getByRole("group", { name: "Plex 实时通知" });
    await expect(hook).toContainText("还没有收到过通知");
    const address = hook.getByLabel("Webhook 地址");
    await expect(address).toHaveValue(/^http:\/\/127\.0\.0\.1:\d+\/api\/plex\/webhook\/[\w-]{20,}$/);
    const first = new URL(await address.inputValue()).pathname;

    // 看完第 8 集，Plex 发来通知：这里重新向 Plex 读取这一集，而不是相信通知里写的内容。
    Object.assign(episodes[1], { viewCount: 1, viewOffset: 0 });
    const event = (ratingKey: string, extra: Record<string, unknown> = {}) => ({
      multipart: {
        payload: JSON.stringify({ event: "media.scrobble", Metadata: { ratingKey, ...extra } }),
      },
    });
    // 把密钥末位换成另一个字符；密钥是随机的，末位本来就可能是 "_"。
    const wrong = first.replace(/.$/, (last) => (last === "_" ? "-" : "_"));
    expect((await request.post(wrong, event("108"))).status()).toBe(404);
    // 通知里谎称第 9 集也看完了，不会被采信。
    expect((await request.post(first, event("108", { viewCount: 5 }))).ok()).toBeTruthy();
    expect((await request.post(first, event("109", { viewCount: 5 }))).ok()).toBeTruthy();
    await expect
      .poll(async () => (await (await request.get(path)).json()).readiness.watch.watched)
      .toBe(2);
    await expect(hook).toContainText("最近一次通知");
    await page.goto("/#/collections/" + cid);
    await expect(summary).toContainText("已看 2 集 · 下一集 S01E09 已就绪");
    await expect(toPlex).toHaveAttribute("href", open("1"));
    // 片库卡片显示与详情相同的就绪和观看进度。
    const filed = (await (await request.get(path)).json()).readiness.done;
    await page.goto("/#/collections");
    const card = page
      .locator(".download-card")
      .filter({ has: page.locator('a[href="#/collections/' + cid + '"]') });
    await expect(card.getByRole("group", { name: "Plex 就绪 3/12" })).toBeVisible();
    await expect(card).toContainText("已看 2 集 · 下一集 S01E09 已就绪");
    // 列表卡片只说看到哪了：没有眼睛图标，去 Plex 的入口只在详情页。
    await expect(card.locator(".icon-eye")).toHaveCount(0);
    await expect(card.getByRole("link", { name: "在 Plex 中打开" })).toHaveCount(0);
    if (filed) await expect(card.locator(".pill")).toHaveText("等 Plex 扫描");

    // 海报墙上也看得到。
    await page.goto("/#/wall");
    await page.getByRole("button", { name: /^筛选条件/ }).click();
    await page.getByLabel("年份", { exact: true }).selectOption("2023");
    await page.getByRole("button", { name: "全年", exact: true }).click();
    await page.getByLabel("Plex 下载状态").selectOption("yes");
    await expect(
      page.locator(".wall-posters .poster", { hasText: "星轨档案" }).locator(".watch-chip"),
    ).toHaveText("已看 2 集");

    // 换一个地址后，旧地址立刻失效。
    await page.goto("/#/settings?section=plex&panel=webhook");
    // 换地址会让旧地址立刻失效，先确认。
    page.once("dialog", (dialog) => void dialog.accept());
    await hook.getByRole("button", { name: "换一个地址" }).click();
    await expect(address).not.toHaveValue(new RegExp(first.split("/").pop()! + "$"));
    expect((await request.post(first, event("108"))).status()).toBe(404);
    const second = new URL(await address.inputValue()).pathname;
    expect((await request.post(second, event("108"))).ok()).toBeTruthy();
  } finally {
    await request.put("/api/settings", { data: { plex_url: "", plex_token: "" } });
    if (cid) await request.delete("/api/collections/" + cid).catch(() => {});
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});
