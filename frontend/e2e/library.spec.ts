import { test, expect } from "./fixtures";

test("单季海报收藏后可刷新和往返详情，列表移出最后一条时能撤销", async ({ page, request }) => {
  const created = await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys: ["S02E01", "S02E02"],
    },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const { id, work } = await created.json();
  const path = "/api/collections/" + id;
  try {
    await page.goto("/#/collections");
    const card = page.locator(".lib-card-wrap", { hasText: work.title });
    const only = page.getByRole("button", { name: /^仅看收藏/ });
    await expect(only).toHaveText(/仅看收藏\s*0/);
    await card.hover();
    await expect(card.getByRole("link").getByRole("button")).toHaveCount(0);
    await card.getByRole("button", { name: "收藏这张片单" }).click();
    await expect(card.getByRole("button", { name: "取消收藏" })).toBeVisible();
    await expect(page).toHaveURL(/#\/collections$/);
    await only.click();
    await expect(page).toHaveURL(/#\/collections\?favorite=1$/);
    await page.reload();
    await expect(only).toHaveAttribute("aria-pressed", "true");
    await card.getByRole("link").click();
    const hero = page.locator(".hero-meta");
    await hero.getByRole("button", { name: "取消收藏" }).click();
    await hero.getByRole("button", { name: "收藏这张片单" }).click();
    await expect(hero.getByRole("button", { name: "取消收藏" })).toHaveText("已收藏");
    await page.getByRole("button", { name: "片库", exact: true }).click();
    await expect(page).toHaveURL(/#\/collections\?favorite=1$/);

    await page.getByRole("group", { name: "片库的看法" }).getByRole("button", { name: "列表" }).click();
    const remove = page.locator(".collection-badges").getByRole("button", { name: "取消收藏" });
    await remove.click();
    await expect(page.locator(".download-card")).toHaveCount(0);
    await expect(page.locator(".empty")).toContainText("还没有收藏片单");
    await expect(page.locator(".empty")).toContainText("不会同步到 Bangumi");
    const notice = page.getByRole("status").filter({ hasText: `已取消收藏《${work.title}》` });
    await notice.getByRole("button", { name: "撤销" }).click();
    await expect(remove).toHaveText("已收藏");
    expect((await (await request.get(path)).json()).favorited_at).toBeTruthy();
    await remove.click();
    await page.getByRole("button", { name: "查看全部片单" }).click();
    await expect(page).toHaveURL(/#\/collections$/);
    await expect(only).toHaveAttribute("aria-pressed", "false");
    await expect(page.locator(".collection-badges").getByRole("button", { name: "收藏这张片单" })).toHaveText("收藏");
  } finally {
    await request.delete(path);
  }
});

test("论坛冷却时可用片名站外检索并读取公开原帖", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" },
      keys: ["movie"],
    },
  })).json();
  const thread = "https://bbs.acgrip.com/thread-88-1-1.html";
  await page.route("**/subtitle-packs?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("source") !== "vcb")
      return route.fulfill({ json: { items: [], issues: [] } });
    const manual = params.get("post") === thread;
    await route.fulfill({ json: {
      items: manual ? [{ label: "字幕.zip", source: "vcb", url: thread }] : [],
      issues: manual ? [] : [{ code: "FORUM_SEARCH_LIMIT", message: "论坛搜索暂时限流" }],
    } });
  });
  await page.goto("/#/collections/" + collection.id);
  await page.getByRole("button", { name: "字幕", exact: true }).click();
  const fallback = page.getByRole("link", { name: "用必应查找论坛原帖" });
  await expect(fallback).toBeVisible();
  const query = async () => new URL((await fallback.getAttribute("href"))!).searchParams.get("q");
  expect(await query()).toBe("site:bbs.acgrip.com ACG字幕分享 " + collection.work.title);
  await page.getByLabel("字幕搜索片名").fill("别名 & 续作");
  await page.getByRole("button", { name: "搜索字幕包" }).click();
  await expect.poll(query).toBe("site:bbs.acgrip.com ACG字幕分享 别名 & 续作");
  await page.getByText("从 VCB 原帖读取附件", { exact: true }).click();
  await page.getByLabel("字幕帖地址").fill(thread);
  await page.getByRole("button", { name: "读取附件", exact: true }).click();
  await expect(page.getByText("字幕.zip")).toBeVisible();
  await expect(fallback).toHaveCount(0);
});

// A RAR5 pack with encrypted names and contents, password "字幕组", holding one
// S01E01.chs.srt. Built with tests/rar_builder.py: rar5(member(..., password=...), password=...).
const LOCKED_RAR =
  "UmFyIRoHAQBXgIskIQQAAAEEICEiIyQlJicoKSorLC0uL0C0D/omd4xfuwQ1rgEBAQEBAQEBAQEBAQEBAQEyTG7c3fomDl3ZPV36f5H8AgICAgICAgICAgICAgICAqTeYxvP2x9veJN3q0ueSwvrwA6zRn9G2DAP+KzrUz11dL06KSuV8SM82uOYBMb0IPfA2o932K2Mf0KSuSQMOmBa9OrAb4+uLNdmbzfH9spsXzDaQ4elaIcc10TWsy3lUIsopV8pZL34kB/O4CHk4OEYEdMEmLCQ1xlH3QK6wChP/EfAFmpEuNyoLSumvo0QO0rEwVO3imY67/dSDH+0f9UDAwMDAwMDAwMDAwMDAwMDohaWWj/pZ+grKSD2EBscQw==";

test("加密 RAR 字幕包可输入密码解压，输错后可重输", async ({ page, request }) => {
  const created = await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")),
    },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const collection = await created.json();
  // 上传走 multipart：密码是表单里 file 旁边的 password 字段。Playwright 读不到带文件的
  // multipart 请求体，所以在页面里记下每次发出的表单。
  const locked = Buffer.from(LOCKED_RAR, "base64");
  type Sent = { password: string | null; size: number };
  await page.addInitScript(() => {
    const seen: Sent[] = [];
    (window as unknown as { __packs: Sent[] }).__packs = seen;
    const original = window.fetch;
    window.fetch = (input, init) => {
      const url = input instanceof Request ? input.url : String(input);
      if (url.endsWith("/subtitle-packs/preview") && init?.body instanceof FormData) {
        const file = init.body.get("file");
        const password = init.body.get("password");
        seen.push({
          password: typeof password === "string" ? password : null,
          size: file instanceof File ? file.size : -1,
        });
      }
      return original(input, init);
    };
  });
  await page.goto("/#/collections/" + collection.id);
  await page.getByRole("button", { name: "字幕", exact: true }).click();
  await page.getByRole("button", { name: "上传字幕包" }).click();
  await page.locator("input[type=file]").setInputFiles({
    name: "整季.chs.rar",
    mimeType: "application/vnd.rar",
    buffer: Buffer.from(LOCKED_RAR, "base64"),
  });
  await expect(page.getByText("「整季.chs.rar」已加密，请输入解压密码")).toBeVisible();
  const password = page.getByLabel("解压密码");
  await password.fill("wrong");
  await page.getByRole("button", { name: "解压并预览" }).click();
  await expect(page.getByText("解压密码不正确，请重新输入「整季.chs.rar」的密码")).toBeVisible();
  await expect(password).toHaveValue("");
  await password.fill("字幕组");
  await page.getByRole("button", { name: "解压并预览" }).click();
  const review = page.getByRole("region", { name: "整季匹配预览" });
  await expect(review.locator(".pack-row").filter({ hasText: "S01E01" })).toContainText("S01E01.chs.srt");
  await expect(password).toHaveCount(0);
  // 文件只选一次，每次换密码都把同一个文件重新发上去。
  const sent = await page.evaluate(() => (window as unknown as { __packs: Sent[] }).__packs);
  expect(sent.map((body) => body.password)).toEqual([null, "wrong", "字幕组"]);
  expect(sent.every((body) => body.size === locked.length)).toBe(true);
});

test("片源偏好对同覆盖范围的发行包生效", async ({ page, request }) => {
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "片源偏好与洗版" }).click();
  await expect(page.locator("#bd-release-groups option")).toHaveCount(20);
  await expect(page.locator('#bd-release-groups option[value="Moozzi2"]')).toHaveCount(1);
  await page.getByRole("combobox", { name: "优先片源" }).selectOption("remux");
  await page
    .getByRole("combobox", { name: "优先分辨率" })
    .selectOption("1080p");
  await page.getByLabel("优先发行组").fill("Orbit");
  await page.getByRole("button", { name: "保存设置" }).click();
  await expect(page.getByText("设置已保存")).toBeVisible();
  const collection = await (
    await request.post("/api/collections", {
      data: {
        work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
        keys: Array.from(
          { length: 12 },
          (_, i) => "S01E" + String(i + 1).padStart(2, "0"),
        ),
      },
    })
  ).json();
  await page.goto("/#/collections/" + collection.id);
  await page.getByRole("button", { name: "选择片源 →" }).click();
  await page.getByRole("button", { name: "搜索片源" }).click();
  await page.getByRole("button", { name: "载入更多" }).first().click();
  const first = page
    .locator(".pathrow")
    .filter({ has: page.getByRole("button", { name: "选择发行包" }) })
    .first();
  await expect(first).toContainText("BD Remux");
  await expect(first).toContainText("片源类型、分辨率、发行组");
  expect(
    (
      await (
        await request.get("/api/collections/" + collection.id + "/transfers")
      ).json()
    ).items,
  ).toHaveLength(0);
});

test("搜索、整季入库与迟到的第 12 集字幕", async ({ page, request }) => {
  await page.goto("/#/wall");
  const search = page.getByRole("searchbox", { name: "搜索作品" });
  await search.fill("星轨档案");
  // 搜索框没有单独的按钮，回车即搜。
  await search.press("Enter");
  await page
    .getByRole("button", { name: /星轨档案.*2023/ })
    .first()
    .click();
  await expect(page.getByLabel("下载季", { exact: true })).toHaveValue("1");
  await page.getByRole("button", { name: "搜索片源" }).click();
  await page.getByRole("button", { name: "选择发行包" }).first().click();
  await page.getByRole("button", { name: "确认下载" }).click();
  await expect(page).toHaveURL(/#\/collections\/[a-f0-9]+$/);
  const cid = page.url().split("/").pop();
  const state = async () =>
    await (await request.get("/api/collections/" + cid)).json();
  await expect
    .poll(async () => (await state()).progress, { timeout: 60000 })
    .toMatchObject({ total: 12, downloaded: 12, subtitled: 11, published: 12 });
  await page.getByRole("button", { name: "字幕", exact: true }).click();
  await page.getByRole("button", { name: "上传字幕包" }).click();
  await page.locator("input[type=file]").setInputFiles({
    name: "S01E12.BD.chs.srt",
    mimeType: "text/plain",
    buffer: Buffer.from(
      "1\n00:00:00,100 --> 00:00:02,000\n星港的航线已经恢复。\n",
    ),
  });
  const review = page.getByRole("region", { name: "整季匹配预览" });
  await expect(review.locator(".pack-row").filter({ hasText: "S01E12" })).toContainText("S01E12.BD.chs.srt");
  expect((await state()).decisions.subtitles || {}).toEqual({});
  await review.getByRole("button", { name: "确认匹配（1 集）" }).click();
  await expect
    .poll(async () => (await state()).progress)
    .toMatchObject({ total: 12, subtitled: 12, published: 12 });
  expect(Object.keys((await state()).decisions.subtitles)).toEqual(["S01E12"]);
  await page.reload();
  await expect(page.getByRole("heading", { name: "星轨档案" })).toBeVisible();
  expect((await state()).report.transfers.length).toBe(1);
});

test("海报墙筛选和跨库选集", async ({ page, request }) => {
  await page.goto("/#/wall");
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await page.getByLabel("年份", { exact: true }).selectOption("2026");
  await page.getByRole("button", { name: "秋季", exact: true }).click();
  await page.getByLabel("WEB", { exact: true }).check();
  await page.getByLabel("排序", { exact: true }).selectOption("score_desc");
  await expect(page.locator(".poster").first()).toContainText("潮汐电台");
  await page.locator(".poster").filter({ hasText: "星路观察局" }).click();
  await expect(page.getByRole("heading", { name: "星轨档案" })).toBeVisible();
  await expect(page.getByLabel("下载季", { exact: true })).toHaveValue(
    "mapped",
  );
  await expect(page.getByText("整季 6 集", { exact: true })).toBeVisible();
  await expect(page.getByLabel("S01E06", { exact: true })).toHaveCount(0);
  const before = (await (await request.get("/api/collections")).json()).items
    .length;
  await page.getByLabel("动漫花园", { exact: true }).uncheck();
  const started = page.waitForRequest(
    (req) =>
      req.url().endsWith("/api/work-searches") && req.method() === "POST",
  );
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  const body = (await started).postDataJSON();
  expect(body.sources).toEqual(["nyaa"]);
  expect(body.keys).toEqual([
    "S01E01",
    "S01E02",
    "S01E03",
    "S01E04",
    "S01E05",
    "S01E06",
  ]);
  await expect(
    page.getByRole("button", { name: "选择发行包" }).first(),
  ).toBeVisible();
  expect(
    (await (await request.get("/api/collections")).json()).items.length,
  ).toBe(before);
});

test("来源没有标集数时无需额外勾选即可确认下载", async ({ page }) => {
  await page.route("**/api/work-searches", async (route) => {
    const reply = await route.fetch();
    const data = await reply.json();
    data.items[0].pack_status = "review";
    await route.fulfill({ response: reply, json: data });
  });
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await page.getByRole("button", { name: "选择发行包" }).first().click();
  const confirm = page.getByRole("button", { name: "确认下载", exact: true });
  await expect(page.getByRole("region", {name: "确认发行包"}).getByRole("checkbox")).toHaveCount(0);
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect(page).toHaveURL(/#\/collections\/[a-f0-9]+$/);
});

test("已知缺集的种子返回错误且没有强制放行选项", async ({ page }) => {
  await page.route("**/api/work-searches/*/download", async (route) => {
    expect(route.request().postDataJSON().confirm_season_pack).toBeUndefined();
    await route.fulfill({
      status: 422, json: { detail: { code: "NOT_SEASON_PACK", message: "种子正片文件清单未覆盖所选整季" } },
    });
  });
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await page.getByRole("button", { name: "选择发行包" }).first().click();
  const confirm = page.getByRole("button", { name: "确认下载", exact: true });
  await confirm.click();
  await expect(page.getByText("种子正片文件清单未覆盖所选整季", { exact: true })).toBeVisible();
  await expect(page.getByRole("region", {name: "确认发行包"}).getByRole("checkbox")).toHaveCount(0);
  await page.getByRole("button", { name: "返回比较" }).click();
});

test("手动磁力和原始种子无需额外勾选即可提交", async ({ page, request }) => {
  const order = await (await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")),
    },
  })).json();
  const endpoint = "/api/collections/" + order.id + "/transfers";
  const inputs: Record<string, unknown>[] = [];
  await page.route("**" + endpoint, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    inputs.push(route.request().postDataJSON());
    await route.fulfill({ status: 202, json: { id: "manual-test", title: "Orbit BDRip", status: "queued" } });
  });
  await page.goto("/#/collections/" + order.id);
  await page.getByRole("button", { name: "选择片源 →" }).click();
  await page.getByText("手动导入磁力或种子", { exact: true }).click();
  const form = page.locator("details").filter({ hasText: "手动导入磁力或种子" });
  await expect(form.getByRole("checkbox")).toHaveCount(0);
  const magnet = "magnet:?xt=urn:btih:" + "a".repeat(40);
  await form.getByLabel("磁力链接").fill(magnet);
  await form.getByRole("button", { name: "提交磁力" }).click();
  await expect.poll(() => inputs.length).toBe(1);
  await form.getByLabel("原始种子").setInputFiles({
    name: "sample.torrent", mimeType: "application/x-bittorrent", buffer: Buffer.from("test fixture"),
  });
  await form.getByRole("button", { name: "提交原始种子" }).click();
  await expect.poll(() => inputs.length).toBe(2);
  expect(inputs[0]).toEqual({ magnet });
  expect(inputs[1]).toEqual({ filename: "sample.torrent", torrent_base64: Buffer.from("test fixture").toString("base64") });
});
