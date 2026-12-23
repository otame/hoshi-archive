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
