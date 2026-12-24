import { test, expect, libraryAsList } from "./fixtures";

test("进行中的片单显示字节进度且支持暂停、继续和确认删除", async ({
  page,
  request,
}) => {
  await libraryAsList(page);
  const task = await (
    await request.post("/api/collections", {
      data: {
        work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" },
        keys: ["movie"],
        policy: { preview: true },
      },
    })
  ).json();
  const path = "/api/collections/" + task.id;
  const search = await (
    await request.post(path + "/searches", { data: { sources: ["nyaa"] } })
  ).json();
  const selected = search.items.find(
    (i: { type: string }) => i.type === "bdrip",
  );
  expect(
    (
      await request.post(path + "/transfers", {
        data: { release_id: selected.id },
      })
    ).ok(),
  ).toBeTruthy();
  await page.goto("/#/collections");
  await expect(
    page
      .getByRole("navigation", { name: "主导航" })
      .getByRole("link", { name: "片库" }),
  ).toHaveAttribute("aria-current", "page");
  await expect(page.getByRole("button", { name: /新建收藏/ })).toHaveCount(0);
  const card = page
    .locator(".download-card")
    .filter({ has: page.locator('a[href="#/collections/' + task.id + '"]') });
  await expect(
    card.getByRole("progressbar", { name: "下载进度" }),
  ).toHaveAttribute("value", "100");
  await card.getByRole("button", { name: "暂停", exact: true }).click();
  await expect(card.getByText("已暂停", { exact: true })).toBeVisible();
  await page.reload();
  await card.getByRole("button", { name: "继续", exact: true }).click();
  await expect(
    card.getByRole("button", { name: "暂停", exact: true }),
  ).toBeVisible();
  await card.getByRole("button", { name: "删除", exact: true }).click();
  const confirm = card.getByRole("group", { name: "确认删除片单" });
  await expect(confirm).toContainText("移除本片单独占的任务，包括正在下载的任务");
  await expect(confirm).toContainText("外部任务和其他片单共用的任务会保留");
  await expect(confirm).toContainText("媒体库和下载目录中的文件不会删除");
  await card.getByRole("button", { name: "取消", exact: true }).click();
  expect((await request.get(path)).ok()).toBeTruthy();
  await card.getByRole("button", { name: "删除", exact: true }).click();
  await card.getByRole("button", { name: "确认删除", exact: true }).click();
  await expect(card).toHaveCount(0);
  expect((await request.get(path)).status()).toBe(404);
});

test("片库多选可以一起删除片单，没删成的留着选中并说明原因", async ({ page, request }) => {
  await libraryAsList(page);
  // 刚建好、还没有下载任务的片单：没有源文件可清理，也没有任务可加速。
  const ids: string[] = [];
  for (const work_ref of [
    { provider: "tmdb", kind: "movie", source_id: "900002" },
    { provider: "tvdb", kind: "movie", source_id: "810002" },
  ]) {
    const created = await request.post("/api/collections", {
      data: { work_ref, keys: ["movie"], policy: { preview: true } },
    });
    expect(created.ok(), await created.text()).toBeTruthy();
    ids.push((await created.json()).id);
  }
  const [removed, stuck] = ids;
  const card = (id: string) =>
    page.locator(".download-card").filter({ has: page.locator(`a[href="#/collections/${id}"]`) });
  let busy = true;
  await page.route("**/api/collections/" + stuck, (route) =>
    route.request().method() === "DELETE" && busy
      ? route.fulfill({ status: 409, json: { detail: "正在交接文件或等待 qB 校验，请稍后重试" } })
      : route.continue(),
  );
  try {
    await page.goto("/#/collections");
    await page.getByRole("button", { name: "多选", exact: true }).click();
    const bar = page.getByRole("region", { name: "多选", exact: true });
    await expect(bar.getByRole("button", { name: "删除", exact: true })).toBeDisabled();
    for (const id of ids) await card(id).getByRole("checkbox").check();
    await bar.getByRole("button", { name: "删除", exact: true }).click();
    const confirm = bar.getByRole("group", { name: "确认删除片单" });
    await expect(confirm).toContainText("删除选中的 2 个片单？");
    await expect(confirm).toContainText("媒体库和下载目录中的文件不会删除");
    await expect(confirm.getByRole("listitem")).toHaveCount(2);
    // 取消不删，选择还在。
    await confirm.getByRole("button", { name: "取消", exact: true }).click();
    await expect(bar).toContainText("已选 2 个片单");
    for (const id of ids) expect((await request.get("/api/collections/" + id)).ok()).toBeTruthy();

    await bar.getByRole("button", { name: "删除", exact: true }).click();
    await confirm.getByRole("button", { name: "确认删除", exact: true }).click();
    await expect(bar).toContainText("已删除 1 个片单，1 个没有删除完成");
    await expect(bar).toContainText("正在交接文件或等待 qB 校验，请稍后重试");
    await expect(card(removed)).toHaveCount(0);
    expect((await request.get("/api/collections/" + removed)).status()).toBe(404);
    await expect(card(stuck).getByRole("checkbox")).toBeChecked();
    await expect(bar).toContainText("已选 1 个片单");

    // 不用重新勾选，直接再试。
    busy = false;
    await bar.getByRole("button", { name: "删除", exact: true }).click();
    await confirm.getByRole("button", { name: "确认删除", exact: true }).click();
    await expect(page.getByRole("status").filter({ hasText: "已删除 1 个片单" })).toBeVisible();
    await expect(bar).toHaveCount(0);
    await expect(card(stuck)).toHaveCount(0);
    expect((await request.get("/api/collections/" + stuck)).status()).toBe(404);
  } finally {
    for (const id of ids) await request.delete("/api/collections/" + id).catch(() => {});
  }
});

test("确认入库立即返回，片单页显示写到第几集", async ({ page, request }) => {
  const task = await (
    await request.post("/api/collections", {
      data: {
        work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" },
        keys: ["movie"],
        policy: { preview: true },
      },
    })
  ).json();
  const path = "/api/collections/" + task.id;
  try {
    const search = await (
      await request.post(path + "/searches", { data: { sources: ["nyaa"] } })
    ).json();
    const selected = search.items.find((i: { type: string }) => i.type === "bdrip");
    await request.post(path + "/transfers", { data: { release_id: selected.id } });
    await expect
      .poll(async () => (await (await request.get(path)).json()).report.rows?.[0]?.status)
      .toBe("ready");
    // 演示文件可以硬链接，不会真的排队复制，这里换上复制中的进度。
    let staging: object | null = null;
    await page.route("**" + path, async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...(await response.json()), ...(staging && { staging }) } });
    });
    await page.goto("/#/collections/" + task.id);
    await page.getByRole("button", { name: "入库预览", exact: true }).click();
    const progress = page.getByRole("group", { name: "入库进度" });
    await expect(progress).toHaveCount(0);
    // 后台正忙：先给任务号，页面轮询，写明排在第几个。
    let asked = 0;
    let preview: Record<string, unknown> = {};
    const queued = { task: "t1", state: "queued", created: 0 };
    await page.route("**" + path + "/plans", async (route) => {
      preview = await (await route.fetch()).json();
      await route.fulfill({ status: 202, json: { ...queued, position: 2 } });
    });
    await page.route("**" + path + "/plans/t1", (route) =>
      route.fulfill({ json: ++asked < 2
        ? { ...queued, position: 1 }
        : { ...queued, state: "done", plan: preview } }));
    await page.getByRole("button", { name: "生成预览" }).click();
    await expect(page.getByText("这份预览排在第 2 个")).toBeVisible();
    await expect(page.getByRole("button", { name: "生成预览" })).toBeDisabled();
    await expect(page.getByText("这份预览排在第 1 个")).toBeVisible();
    await expect(page.getByLabel("计划汇总")).toHaveText("新增正片1替换旧版0保持不变0冲突0新增特典1移除旧文件0");
    staging = { state: "writing", done: 2, total: 6, episodes: true, item: "S01E03", percent: 42 };
    await page.getByRole("button", { name: "执行此计划" }).click();
    await expect(page.getByText("已安排入库，后台会依次写入")).toBeVisible();
    await expect(progress).toContainText("正在写入 S01E03，第 3 集，共 6 集，当前文件 42%。");
    staging = null;
    await expect(progress).toHaveCount(0);
    await expect
      .poll(async () => (await (await request.get(path)).json()).progress.published)
      .toBe(1);
  } finally {
    await request.delete(path);
  }
});

test("入库预览列出换掉的旧片和旧库独有的特典，可以选择留下", async ({ page, request }) => {
  const task = await (
    await request.post("/api/collections", {
      data: { work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" }, keys: ["movie"], policy: { preview: true } },
    })
  ).json();
  const path = "/api/collections/" + task.id;
  const extras = ["Digest 1.mkv", "NCOP.mkv"].map((name, i) => ({
    name, path: "/media/Show/Other/" + name, size: 1048576, unique: i === 0, kept: false,
  }));
  const decided: object[] = [];
  await page.route("**" + path + "/plans", (route) => route.fulfill({ json: {
    id: "p1", plan_version: "v1", issues: [], files: [],
    summary: {
      added: 0, replaced: 1, kept: 0, conflicts: 0, extras_added: 1,
      removed_files: extras.filter((x) => !x.kept).length + 1, removed_bytes: 3145728, removed_subtitles: 0,
      replacements: [{
        key: "movie", destination: "/media/Show/Show.mkv", old_subtitles: ["旧名.chs.ass"], new_subtitles: ["Show.zh.ass"],
        old: [{ path: "/media/Show/[旧组] 旧名.mkv", size: 1048576, tracks: { audio: ["jpn AAC 2 声道"], subtitles: [] } }],
        tracks: { audio: ["jpn FLAC 2 声道"], subtitles: [] },
      }],
      old_extras: extras,
    },
  } }));
  await page.route("**/api/issues/*/resolve", async (route) => {
    decided.push(route.request().postDataJSON());
    extras[0].kept = true;
    await route.fulfill({ json: { ok: true } });
  });
  try {
    await page.goto("/#/collections/" + task.id + "?tab=plans");
    await page.getByRole("button", { name: "生成预览" }).click();
    await expect(page.getByLabel("计划汇总")).toContainText("替换旧版1");
    await page.getByText("逐集查看换掉的旧片（1）").click();
    await expect(page.locator(".plan-replacements")).toContainText("[旧组] 旧名.mkv");
    await expect(page.locator(".plan-replacements")).toContainText("jpn AAC 2 声道 → jpn FLAC 2 声道");
    const group = page.getByRole("group", { name: "旧版特典的去留" });
    await expect(group).toContainText("旧库独有且将移除 1 个特典，共 1 MiB");
    await group.getByRole("checkbox", { name: /Digest 1/ }).check();
    await group.getByRole("button", { name: "保存去留并重新生成预览" }).click();
    await expect(group).toContainText("旧版特典 2 个");
    expect(decided).toEqual([{ action: "keep_extras", files: [extras[0].path] }]);
    await expect(page.getByLabel("计划汇总")).toContainText("移除旧文件2 个");
  } finally {
    await request.delete(path);
  }
});

test("只补一集的片单分开写本次和整季，库里原有的集不算缺片", async ({ page, request }) => {
  const keys = Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0"));
  const task = await (
    await request.post("/api/collections", {
      data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" }, keys },
    })
  ).json();
  const path = "/api/collections/" + task.id;
  await page.route("**" + path, async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    Object.assign(body.readiness, {
      total: 12, ready: 11, settled: 11, plex: "listed",
      stages: { library: 11, downloading: 1 },
      requested: { done: 0, total: 1, keys: ["S01E12"] },
      episodes: keys.map((key, i) => ({
        key, stage: i < 11 ? "library" : "downloading", watched: false, progress: 0,
      })),
    });
    await route.fulfill({ response, json: body });
  });
  try {
    await page.goto("/#/collections/" + task.id);
    const meter = page.getByRole("group", { name: "Plex 就绪 11/12" });
    await expect(meter).toContainText("本次补 0/1 集 · 11 集库内已有");
    await expect(meter.locator(".ready-stages")).toHaveText("下载中 1 集");
    const first = page.getByRole("button", { name: /^S01E01/ });
    await expect(first).toContainText("库内已有");
    await expect(first).not.toContainText(/未下载|缺片/);
    await expect(page.getByRole("button", { name: /^S01E12/ })).toContainText("未下载");
  } finally {
    await request.delete(path);
  }
});

test("自动入库的片单可以只让这次下载先预览，提交前后都说明生效方式", async ({ page, request }) => {
  // 这部电影前面的用例没有入过库：演示片库是整个文件共用的。
  const task = await (
    await request.post("/api/collections", {
      data: { work_ref: { provider: "tvdb", kind: "movie", source_id: "810002" }, keys: ["movie"] },
    })
  ).json();
  const path = "/api/collections/" + task.id;
  try {
    await page.goto("/#/collections/" + task.id);
    await page.getByRole("button", { name: "选择片源 →" }).click();
    await page.getByRole("button", { name: "搜索片源", exact: true }).click();
    await page.locator(".release").first().getByRole("button", { name: "选择发行包" }).click();
    const dock = page.getByRole("region", { name: "确认发行包" });
    await expect(dock).toContainText("不勾选时，整理好后自动入库");
    await dock.getByLabel("这次先预览，核对后再入库").check();
    await dock.getByRole("button", { name: "确认下载", exact: true }).click();
    await expect(page.getByText(/下载任务已受理.*整理好后等你核对预览，再写入媒体库/)).toBeVisible();
    await expect
      .poll(async () => (await (await request.get(path)).json()).report.rows?.[0]?.status, { timeout: 30_000 })
      .toBe("ready");
    await expect(page.getByText("这次下载选了先预览，核对后再写入媒体库。")).toBeVisible();
    // 确认之前，媒体库里什么都没有写。
    expect((await (await request.get(path)).json()).progress.published).toBe(0);
    await page.getByRole("button", { name: "入库预览", exact: true }).click();
    await page.getByRole("button", { name: "生成预览" }).click();
    await page.getByRole("button", { name: "执行此计划" }).click();
    await expect
      .poll(async () => (await (await request.get(path)).json()).progress.published, { timeout: 30_000 })
      .toBe(1);
  } finally {
    await request.delete(path).catch(() => {});
  }
});

test("改过集号的单集下载写明原编号和现在的集，空出来的集可以再选", async ({ page, request }) => {
  const task = await (
    await request.post("/api/collections", {
      data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" }, keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")) },
    })
  ).json();
  const path = "/api/collections/" + task.id;
  const transfers = [
    { id: "a", title: "虚构短剧 - 01", status: "ready", target_keys: ["S01E01"], effective_keys: ["S01E02"] },
    { id: "b", title: "虚构短剧 - 03", status: "ready", target_keys: ["S01E03"], effective_keys: [] },
  ];
  await page.route("**" + path, async (route) => {
    const c = await (await route.fetch()).json();
    await route.fulfill({ json: { ...c, report: { ...c.report, transfers } } });
  });
  try {
    await page.goto("/#/collections/" + task.id);
    await page.getByRole("button", { name: "选择片源 →" }).click();
    const list = page.getByRole("region", { name: "下载器任务" });
    await expect(list).toContainText("提交时是 S01E01，改后对应 S01E02。S01E01 已空出来，可以重新下载");
    await expect(list).toContainText("提交时是 S01E03，已改为不入库，不再占用集号");
    await page.getByRole("button", { name: "WEB 完结" }).click();
    await page.getByText("手动导入磁力或种子", { exact: true }).click();
    const range = page.getByLabel("导入范围");
    await expect(range.locator("option[value=S01E01]")).toBeEnabled();
    await expect(range.locator("option[value=S01E02]")).toBeDisabled();
    await expect(range.locator("option[value=S01E03]")).toBeEnabled();
  } finally {
    await request.delete(path).catch(() => {});
  }
});

test("只收其中几集：先核对清单，缺集和多出来的文件定好以后才提交", async ({ page, request }) => {
  const keys = Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0"));
  const task = await (
    await request.post("/api/collections", {
      data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" }, keys, policy: { preview: true } },
    })
  ).json();
  const path = "/api/collections/" + task.id;
  const torrent = (name: string, names: string[]) => ({
    name: name + ".torrent", mimeType: "application/x-bittorrent",
    buffer: Buffer.from("d4:infod5:filesl" +
      names.map((n) => "d6:lengthi1e4:pathl" + n.length + ":" + n + "ee").join("") +
      "e4:name" + name.length + ":" + name + "6:pieces20:abcdefghijklmnopqrstee"),
  });
  try {
    await page.goto("/#/collections/" + task.id);
    await page.getByRole("button", { name: "选择片源 →" }).click();
    await page.getByText("手动导入磁力或种子", { exact: true }).click();
    const panel = page.locator("details").filter({ hasText: "手动导入磁力或种子" });
    const upload = panel.getByLabel("原始种子", { exact: true });
    await upload.setInputFiles(torrent("Pack A", ["S01E09.mkv", "S01E10.mkv", "S01E12.mkv"]));
    // 按整张片单提交时写明缺哪些集，不创建任务。
    await panel.getByRole("button", { name: "提交原始种子" }).click();
    await expect(page.locator(".releases").getByText(/未覆盖所选整季：缺 S01E01、/)).toBeVisible();
    await expect(panel).toContainText("已对应 3 集");
    await panel.getByLabel("下载范围").selectOption({ label: "只收其中几集" });
    for (const key of ["S01E10", "S01E11", "S01E12"])
      await panel.getByRole("checkbox", { name: new RegExp("^" + key) }).check();
    await panel.getByRole("button", { name: "核对文件清单" }).click();
    await expect(panel).toContainText("所选 3 集，已对应 2 集 · 缺 S01E11");
    await expect(panel.getByRole("listitem").filter({ hasText: "S01E09" })).toContainText("不在所选的集里");
    await panel.getByRole("checkbox", { name: /^S01E11/ }).uncheck();
    await panel.getByRole("button", { name: "重新核对" }).click();
    await panel.getByRole("button", { name: "其余 1 个文件都不入库" }).click();
    await panel.getByRole("button", { name: "重新核对" }).click();
    await expect(panel).toContainText("文件和所选的集都对得上");
    await panel.getByRole("button", { name: "提交原始种子" }).click();
    const list = page.getByRole("region", { name: "下载器任务" });
    await expect(list).toContainText("只收 S01E10、S01E12");

    // 后半季从 01 重新数：按提示设好偏移。
    await upload.setInputFiles(torrent("Pack B", ["[01].mkv", "[02].mkv", "[03].mkv"]));
    await panel.getByLabel("下载范围").selectOption({ label: "只收其中几集" });
    for (const key of ["S01E04", "S01E05", "S01E06"])
      await panel.getByRole("checkbox", { name: new RegExp("^" + key) }).check();
    await panel.getByRole("button", { name: "核对文件清单" }).click();
    await panel.getByRole("button", { name: "偏移 +3" }).click();
    await expect(panel.getByLabel("集号偏移")).toHaveValue("3");
    await panel.getByRole("button", { name: "重新核对" }).click();
    await expect(panel).toContainText("文件和所选的集都对得上");
  } finally {
    await request.delete(path).catch(() => {});
  }
});

test("清单缺集时可以只收现有的集，单个特别篇只确认一次，等不到清单可以重新获取", async ({ page, request }) => {
  const task = await (
    await request.post("/api/collections", {
      data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" }, keys: ["S00E01"] },
    })
  ).json();
  const path = "/api/collections/" + task.id;
  const file = (relative: string, key: string | null) => ({
    relative, keys: key ? [key] : [], state: key ? "match" : "unknown", numbers: key ? [1] : [],
    season: null, special: false, recap: false, confirmed: false,
  });
  const review = {
    id: "a", title: "虚构短剧 TVSP", source: "nyaa", status: "pack_review", message: "请核对文件",
    coverage: { keys: ["S00E01"], offset: 0, missing: ["S00E01"], files: [file("虚构短剧/虚构短剧 TVSP.mkv", null)] },
  };
  let transfers: object[] = [review];
  let targets: object[] | null = null;
  await page.route("**" + path, async (route) => {
    const c = await (await route.fetch()).json();
    await route.fulfill({ json: { ...c, ...(targets && { targets }), report: { ...c.report, transfers } } });
  });
  const confirmed: object[] = [];
  await page.route("**" + path + "/transfers/*/confirm-season", async (route) => {
    confirmed.push(route.request().postDataJSON());
    await route.fulfill({ json: { ok: true } });
  });
  const list = page.getByRole("region", { name: "下载器任务" });
  const open = async () => {
    await page.goto("/#/collections/" + task.id);
    await page.reload();
    await page.getByRole("button", { name: "选择片源 →" }).click();
  };
  try {
    await open();
    await expect(list).toContainText("虚构短剧 TVSP.mkv → S00E01");
    await list.getByRole("button", { name: "确认就是 S00E01" }).click();
    await expect.poll(() => confirmed).toEqual([
      { confirm_season_pack: true, files: { "虚构短剧/虚构短剧 TVSP.mkv": "S00E01" } },
    ]);

    targets = [1, 2, 3].map((n) => ({ key: "S01E0" + n, season: 1, episode: n, title: "第 " + n + " 集", date: "2020-01-0" + n }));
    transfers = [{
      ...review, status: "pack_incomplete", message: "缺 S01E02",
      coverage: {
        keys: ["S01E01", "S01E02", "S01E03"], offset: 0, missing: ["S01E02"],
        files: [file("S01E01.mkv", "S01E01"), file("S01E03.mkv", "S01E03")],
      },
    }];
    await open();
    await expect(list).toContainText("清单里缺集");
    await expect(list).toContainText("缺 S01E02");
    await list.getByRole("button", { name: "已核对，收这 2 集" }).click();
    await expect.poll(() => confirmed.at(-1)).toEqual({
      confirm_season_pack: true, target_keys: ["S01E01", "S01E03"], episode_offset: 0,
    });

    transfers = [{ ...review, status: "metadata", coverage: undefined, manifest_wait: { since: null, attempts: 0, reason: "" } }];
    await page.route("**" + path + "/transfers/a/manifest", (route) => route.fulfill({
      status: 409, json: { detail: { code: "HASH_CONFLICT", message: "这个种子和正在等待的任务不是同一个，没有使用" } },
    }));
    await open();
    await list.getByRole("button", { name: "重新获取文件清单" }).click();
    await expect(list).toContainText("不是同一个，没有使用");
    await expect(list.getByLabel("改用种子文件")).toBeEnabled();
  } finally {
    await request.delete(path).catch(() => {});
  }
});
