import { expect, test } from "./fixtures";

test("OpenList 先测试再随底部保存栏保存，令牌不回显且不能随地址迁移", async ({ page }) => {
  let connected = false;
  const url = "http://openlist:5244";
  const folder = "/115/AnimeBD";
  await page.route("**/api/settings", async route => {
    const original = await (await route.fetch()).json();
    await route.fulfill({ json: { ...original, mode: "live" } });
  });
  await page.route("**/api/openlist", route => {
    if (route.request().method() === "PUT") {
      expect(route.request().postDataJSON()).toEqual({ url, folder, token: "private" });
      connected = true;
    }
    if (route.request().method() === "DELETE") connected = false;
    return route.fulfill({ json: connected ? { connected, url, folder } : { connected } });
  });
  await page.route("**/api/openlist/test", route => {
    expect(route.request().postDataJSON()).toEqual({ url, folder, token: connected ? "" : "private" });
    return route.fulfill({ json: { connected: true } });
  });
  await page.goto("/#/settings?section=download&panel=openlist");
  const card = page.locator("#settings-panel-openlist");
  await expect(card).toBeInViewport();
  const address = card.getByLabel("OpenList 地址");
  const token = card.getByLabel("OpenList 令牌", { exact: true });
  const dock = page.getByRole("group", { name: "未保存的更改" });
  const save = dock.getByRole("button", { name: "保存设置" });
  const check = card.getByRole("button", { name: "测试 OpenList" });
  // 不再有单独的「保存 OpenList」：和其他设置一起由底部保存栏提交。
  await expect(page.getByRole("button", { name: "保存 OpenList" })).toHaveCount(0);
  await address.fill(url);
  await token.fill("private");
  await check.click();
  await expect(page.getByText(/已找到 115 Cloud 下载工具/)).toBeVisible();
  // 头部标记按已保存的连接：还没保存时是「未配置」，保存后测试通过的结果让它变成「已验证」。
  await expect(card.locator(".pill")).toHaveText("未配置");
  await expect(dock).toContainText("下载与字幕");
  await save.click();
  await expect(page.getByText("设置已保存")).toBeVisible();
  await expect(card.locator(".pill")).toHaveText("已验证");
  await expect(card.getByRole("status")).not.toContainText("基于未保存更改");
  await expect(token).toHaveValue("");
  await expect(token).toHaveAttribute("placeholder", "已保存，留空沿用");
  await check.click();
  await expect(page.getByText(/已找到 115 Cloud 下载工具/)).toBeVisible();
  // 换了地址就不能沿用已保存的令牌：测试按钮不可用，保存时定位到令牌一栏。
  await address.fill("http://elsewhere");
  await expect(check).toBeDisabled();
  await save.click();
  await expect(dock.getByRole("alert")).toHaveText("更换 OpenList 地址后需要重新填写令牌");
  await expect(token).toBeFocused();
  page.once("dialog", dialog => dialog.accept());
  await card.getByRole("button", { name: "断开 OpenList" }).click();
  await expect(address).toHaveValue("");
  await expect(dock).toHaveCount(0);
});

test("选择 115 直下，任务列表里可单独加速公开任务或停止已有加速", async ({ page, request }) => {
  await page.route("**/api/openlist", route => route.fulfill({ json: { connected: true } }));
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")) },
  })).json();
  expect(collection.id, JSON.stringify(collection)).toBeTruthy();
  await page.route("**/api/work-searches/*/download", route => {
    expect(route.request().postDataJSON().downloader).toBe("115");
    return route.fulfill({ json: { collection_id: collection.id } });
  });
  await page.route("**/api/collections/*/transfers", route => route.fulfill({
    json: { items: [
      { id: "plain", title: "公开单集 S01E01", source: "mikan", status: "downloading", progress: 0.4, boostable: true },
      { id: "demo", title: "BDRip", source: "nyaa", status: "downloading", progress: 0.4,
        cloud: { kind: "boost", phase: "sync", progress: 1, total: 300, done: 100, message: "正在从 115 回传至本地" } },
      { id: "recheck", title: "校验没过", source: "nyaa", status: "downloading", progress: 0.007,
        cloud: { kind: "boost", phase: "failed", progress: 1, total: 2048, done: 2048, message: "回传完成，但 qB 校验没有通过",
          failure: { stage: "checking", code: "QB_RECHECK", expected: 2048, actual: 2048, valid: 0.007 } } },
      { id: "offline", title: "离线失败", source: "nyaa", status: "downloading", progress: 0,
        cloud: { kind: "boost", phase: "failed", progress: 0, total: 0, done: 0, message: "115 离线任务失败",
          failure: { stage: "cloud", code: "OFFLINE_FAILED", expected: 0, actual: 0 } } },
      { id: "waiting", title: "没有清单", source: "nyaa", status: "downloading", progress: 0, boostable: false,
        manifest_wait: { since: Date.now() / 1000 - 3 * 3600 - 60, attempts: 4, checked: Date.now() / 1000 - 60,
          reason: "下载器还没有返回文件清单" } },
    ] },
  }));
  let cancelled = false;
  let boosted = false;
  await page.route("**/api/collections/*/transfers/plain/openlist", route => {
    expect(route.request().postDataJSON()).toEqual({ action: "boost" });
    boosted = true;
    return route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/collections/*/transfers/demo/openlist", route => {
    expect(route.request().postDataJSON()).toEqual({ action: "cancel" });
    cancelled = true;
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await page.getByRole("button", { name: "选择发行包" }).first().click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  await expect(dock.getByLabel("下载方式")).toHaveValue("qb");
  await page.route("**/api/work-transfers/inspect", route => {
    const partial = route.request().postDataJSON().downloader !== "115";
    return route.fulfill({ json: {
      keys: ["S01E01"], files: [], missing: [],
      sizes: { total: 2048, download: partial ? 1024 : 2048, library: 1024,
        partial, unused_videos: 1, unused_bytes: 1024 },
    } });
  });
  await dock.getByRole("button", { name: "核对文件清单" }).click();
  await expect(dock).toContainText("在 qB 里设为不下载");
  await dock.getByLabel("下载方式").selectOption("115");
  await expect(dock).not.toContainText("在 qB 里设为不下载");
  await dock.getByRole("button", { name: "核对文件清单" }).click();
  await expect(dock).toContainText("会下载 2 KiB");
  await expect(dock).toContainText("115 不能只取一部分文件");
  await dock.getByRole("button", { name: "确认下载" }).click();
  await expect(page).toHaveURL(new RegExp("collections/" + collection.id + "$"));
  await page.getByRole("button", { name: "片源与下载" }).click({ timeout: 8000 });
  const row = (title: string) => page.locator(".transfer").filter({ hasText: title });
  await expect(row("BDRip").getByLabel("115 云下载进度")).toHaveAttribute("value", "1");
  await expect(row("BDRip").getByLabel("115 本地回传进度")).toHaveAttribute("value", "100");
  // 校验没过和离线失败各说各的，写明停在哪一步。
  await expect(row("校验没过")).toContainText(
    "停在「等待 qB 校验」 · 应回传 2 KiB，实际 2 KiB · 校验时有效进度 0.7% · 错误码 QB_RECHECK");
  await expect(row("离线失败")).toContainText("停在「云端下载」 · 错误码 OFFLINE_FAILED");
  // 清单没到时没有加速按钮，写明等了多久、试过几次。
  await expect(row("没有清单")).toContainText(/等待文件清单，已等 3 小时 · 读取失败 4 次，上次 \d\d:\d\d · 下载器还没有返回文件清单/);
  await expect(row("没有清单").getByRole("button", { name: "115 加速" })).toHaveCount(0);
  await page.locator(".transfer").getByRole("button", { name: "115 加速" }).click();
  await expect.poll(() => boosted).toBe(true);
  await expect(page.locator(".cloud115-transfer")).toHaveCount(3);
  await page.getByRole("button", { name: "停止加速" }).click();
  await expect.poll(() => cancelled).toBe(true);
});

test("已连接 115 时 U2 私种仍仅交给 qBittorrent", async ({ page }) => {
  await page.route("**/api/openlist", route => route.fulfill({ json: { connected: true } }));
  await page.route("**/api/work-searches", route => route.fulfill({ json: {
    id: "private-search", status: "done", sources: [{ source: "u2", status: "ok" }],
    items: [{
      id: "private", title: "星轨档案 BDRip", type: "bdrip", sources: ["u2"],
      origins: [{ id: "private-origin", source: "u2" }],
    }],
  } }));
  await page.route("**/api/work-searches/*/download", route => route.fulfill({
    status: 409, json: { detail: "测试任务，未实际提交" },
  }));
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByLabel("U2", { exact: true }).check();
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await page.getByRole("button", { name: "选择发行包" }).click();
  const dock = page.getByRole("region", { name: "确认发行包" });
  await expect(dock).toContainText("U2 私种仅使用 qBittorrent 下载");
  await expect(dock.getByLabel("下载方式")).toHaveCount(0);
  const request = page.waitForRequest("**/api/work-searches/*/download");
  await dock.getByRole("button", { name: "确认下载" }).click();
  const body = (await request).postDataJSON();
  expect(body.origin_id).toBe("private-origin");
  expect(body.downloader ?? "qb").toBe("qb");
});

test("手动导入选 115 云下载直接提交，不弹确认框", async ({ page, request }) => {
  await page.route("**/api/openlist", route => route.fulfill({ json: { connected: true } }));
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")) },
  })).json();
  expect(collection.id, JSON.stringify(collection)).toBeTruthy();
  const magnet = "magnet:?xt=urn:btih:" + "ab".repeat(20);
  let sent: unknown = null;
  await page.route("**/api/collections/*/transfers", route => {
    if (route.request().method() !== "POST") return route.fallback();
    sent = route.request().postDataJSON();
    return route.fulfill({ status: 202, json: { id: "cloud", title: "Show", source: "manual", status: "queued" } });
  });
  // Without a handler Playwright dismisses dialogs, so a leftover confirm would block the request.
  await page.goto("/#/collections/" + collection.id);
  await page.getByRole("button", { name: "片源与下载" }).click({ timeout: 8000 });
  await page.getByText("手动导入磁力或种子").click();
  await page.getByLabel("下载方式").selectOption("115");
  await page.getByLabel("磁力链接").fill(magnet);
  await page.route("**/api/collections/*/transfers/inspect", route => route.fulfill({ json: {
    keys: ["S01E01"], files: [], missing: [], message: "等待下载器取得文件清单",
  } }));
  const checked = page.waitForRequest("**/api/collections/*/transfers/inspect");
  await page.getByRole("button", { name: "核对文件清单" }).click();
  expect((await checked).postDataJSON()).toMatchObject({ magnet, downloader: "115", public_confirmed: true });
  await page.getByRole("button", { name: "提交磁力" }).click();
  await expect(page.getByText("下载任务已受理 · Show")).toBeVisible();
  expect(sent).toMatchObject({ magnet, downloader: "115", public_confirmed: true });
  await page.getByRole("button", { name: "WEB 完结" }).click();
  await page.getByLabel("导入范围").selectOption("S01E02");
  await expect(page.getByLabel("下载方式")).toHaveValue("qb");
  await page.getByLabel("下载方式").selectOption("115");
  const second = "magnet:?xt=urn:btih:" + "cd".repeat(20);
  await page.getByLabel("磁力链接").fill(second);
  await page.getByRole("button", { name: "提交磁力" }).click();
  await expect.poll(() => sent).toMatchObject({
    magnet: second, downloader: "115", public_confirmed: true, role: "episode", target_keys: ["S01E02"],
  });
});

test("片单页右上角点 115 加速，进度显示在下载进度区和片库海报上", async ({ page, request }) => {
  await page.route("**/api/openlist", route => route.fulfill({ json: { connected: true } }));
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")) },
  })).json();
  expect(collection.id, JSON.stringify(collection)).toBeTruthy();
  let boosted = false;
  const progress = () => ({
    count: 1, known: 1, finished: 0, completed_bytes: 40, total_bytes: 100, fraction: 0.4,
    statuses: ["downloading"], accelerable: boosted ? 0 : 1,
    ...(boosted ? { cloud: { kind: "boost", phase: "sync", message: "正在从 115 回传至本地",
      progress: 1, done: 50, total: 200, count: 1 } } : {}),
  });
  await page.route("**/api/collections/" + collection.id, async route => {
    if (route.request().method() !== "GET") return route.fallback();
    const original = await (await route.fetch()).json();
    await route.fulfill({ json: { ...original, download_progress: progress() } });
  });
  await page.route("**/api/collections", async route => {
    if (route.request().method() !== "GET") return route.fallback();
    const original = await (await route.fetch()).json();
    await route.fulfill({ json: { ...original, items: original.items.map((c: { id: string }) =>
      c.id === collection.id ? { ...c, download_progress: progress() } : c) } });
  });
  await page.route("**/api/cloud-boost", route => {
    expect(route.request().postDataJSON()).toEqual({ ids: [collection.id] });
    boosted = true;
    return route.fulfill({ status: 202, json: { boosted: 1, skipped: [] } });
  });
  await page.goto("/#/collections/" + collection.id);
  const actions = page.locator(".collection-hero .download-actions");
  await expect(actions.getByRole("button", { name: "暂停" })).toBeVisible();
  await expect(page.getByLabel("115 进度")).toHaveCount(0);
  await actions.getByRole("button", { name: "115 加速" }).click();
  const bar = page.locator(".collection-progress").getByLabel("115 进度");
  await expect(bar).toHaveAttribute("value", "25");
  await expect(page.locator(".collection-progress")).toContainText("115 加速 · 正在从 115 回传至本地");
  await expect(actions.getByRole("button", { name: "115 加速" })).toHaveCount(0);

  await page.goto("/#/collections");
  const poster = page.locator(`a.lib-card[href="#/collections/${collection.id}"]`);
  await expect(poster.locator(".poster-flag")).toContainText("115 回传");
  await expect(poster.locator(".poster-flag b")).toHaveText("25%");
});
