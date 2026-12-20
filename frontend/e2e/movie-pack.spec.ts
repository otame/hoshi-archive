import { expect, test, type APIRequestContext, type Page } from "./fixtures";

// 一个下载里有前后篇两部电影和各自的花絮：片单页上说明哪个是正片、哪些是花絮，
// 另一部收进它自己的片单。
const FIRST = "Movie/劇場版 #1 【前編】.mkv";
const SECOND = "Movie/劇場版 #2 【後編】.mkv";
const CLIPS = ["Movie/朗読劇 1.mkv", "Movie/朗読劇 2.mkv"];
const video = (relative: string, more: object = {}) => ({
  relative, asset_id: "tr:" + relative, transfer_id: "tr", keys: [], mapping: null, ...more,
});

async function unmatchedMovie(page: Page, request: APIRequestContext) {
  const created = await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" }, keys: ["movie"] },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const id = (await created.json()).id as string;
  const path = "/api/collections/" + id;
  const file = video("未识别的影片.mkv");
  const mappings = { [file.asset_id]: ["movie"] };
  const issue = {
    id: id + ".mapping", code: "MAPPING_REQUIRED", message: "请确认该文件的季集范围",
    relative: file.relative, asset_id: file.asset_id,
  };
  const state = { saved: false, matched: false };
  const report = () => ({
    plan_version: state.matched ? "new" : state.saved ? "other-change" : "old",
    issues: state.matched ? [] : [issue],
    videos: [state.matched ? { ...file, keys: ["movie"], mapping: "manual" } : file],
    transfers: [{ id: "tr", title: "电影", status: "ready", verified_keys: [] }],
  });
  await page.route("**" + path, async (route) => {
    const c = await (await route.fetch()).json();
    await route.fulfill({ json: {
      ...c, decisions: state.saved ? { mappings } : {}, report: { ...c.report, ...report() },
    } });
  });
  await page.goto("/#/collections/" + id);
  await page.getByText("修正文件与目标集的对应").click();
  const files = page.getByLabel("下载里的视频");
  await files.getByRole("combobox").selectOption({ label: "正片" });
  const save = page.getByRole("button", { name: "保存这 1 个对应" });
  return { path, url: "**/api/issues/" + id + ".manual/resolve", mappings, state, report, files, save };
}

test("手动指定正片后立即反馈保存结果，后台匹配期间不能重复提交", async ({ page, request }) => {
  const { path, url, mappings, state, report, files, save } = await unmatchedMovie(page, request);
  const confirm = Promise.withResolvers<void>();
  await page.route(url, async (route) => {
    expect(route.request().postDataJSON()).toEqual({ action: "resequence", mappings, extras: [] });
    await confirm.promise;
    state.saved = true;
    await route.fulfill({ json: { decisions: { mappings }, report: report() } });
  });
  try {
    await save.click();
    await expect(page.getByRole("button", { name: "保存中…" })).toBeDisabled();
    const refresh = page.waitForResponse((r) => state.saved && r.url().endsWith(path));
    confirm.resolve();
    await refresh;
    await expect(page.getByRole("button", { name: "已保存，正在匹配…" })).toBeDisabled();
    await expect(files).toContainText("已指定：正片");
    await expect(page.getByText(/请确认该文件的季集范围/)).toHaveCount(0);
    await expect(page.locator(".ep-row")).not.toContainText("已入库");

    state.matched = true;
    await expect(files).toContainText("现在：正片（手动指定）");
    await expect(page.getByRole("button", { name: "没有改动" })).toBeDisabled();
  } finally {
    confirm.resolve();
    await request.delete(path).catch(() => {});
  }
});

test("保存失败在对应表单里说明原因，保留正片选择供重试", async ({ page, request }) => {
  const { path, url, files, save } = await unmatchedMovie(page, request);
  const detail = "下载文件已变化，请刷新后重新选择";
  await page.route(url, (route) => route.fulfill({ status: 409, json: { detail } }));
  try {
    await save.click();
    await expect(page.locator("details").filter({ has: files })).toContainText(detail);
    await expect(files.getByRole("combobox")).toHaveValue("movie");
    await expect(files).toContainText("现在：没对上");
    await expect(save).toBeEnabled();
  } finally {
    await request.delete(path).catch(() => {});
  }
});

test("电影片单能指定正片和花絮，并把另一部电影收进它的片单", async ({ page, request }) => {
  const created = await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" },
      keys: ["movie"],
      policy: { preview: true },
    },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const id = (await created.json()).id as string;
  const decisions: Record<string, unknown>[] = [];
  const shared: Record<string, unknown>[] = [];
  let claimed = false;
  await page.route("**/api/collections/" + id, async (route) => {
    const reply = await route.fetch();
    const c = await reply.json();
    const film = { code: "OTHER_FILM", message: "同一个下载里还有另一部电影", relative: FIRST, asset_id: "tr:" + FIRST };
    await route.fulfill({
      json: {
        ...c,
        report: {
          ...c.report,
          transfers: [{ id: "tr", title: "两部电影合集", status: "ready", verified_keys: [] }],
          issues: claimed ? [] : [{ ...film, id: id + ".film" }],
          videos: [
            ...(claimed ? [] : [video(FIRST, { mapping: "film" })]),
            video(SECOND, { keys: ["movie"], mapping: "movie_identity" }),
            ...CLIPS.map((clip) => video(clip)),
          ],
        },
      },
    });
  });
  await page.route("**/api/collections/" + id + "/films", async (route) => {
    if (route.request().method() === "POST") {
      shared.push(route.request().postDataJSON());
      claimed = true;
      await route.fulfill({ json: { id: "first", title: "前篇" } });
      return;
    }
    await route.fulfill({
      json: {
        items: [
          {
            asset_id: "tr:" + FIRST, relative: FIRST, query: "前篇",
            collections: [{ id: "first", title: "前篇", year: 2025, provider: "tmdb", source_id: "900099" }],
          },
        ],
      },
    });
  });
  await page.route("**/api/issues/**", async (route) => {
    decisions.push(route.request().postDataJSON());
    await route.fulfill({ json: {} });
  });
  try {
    await page.goto("/#/collections/" + id);
    await page.getByText("修正文件与目标集的对应").click();
    const files = page.getByLabel("下载里的视频");
    await expect(files.getByRole("combobox")).toHaveCount(4);
    // 电影没有「从第几集排起」，也不再因为「后面没有集了」存不了。
    await expect(page.getByLabel("第一个文件对应")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "没有改动" })).toBeDisabled();
    // 两个正片撞在一起时提醒，改成花絮就能保存；没改的文件不会一起发出去。
    await files.getByLabel(CLIPS[0] + " 的用途").selectOption({ label: "正片" });
    await expect(page.getByText(/还有别的文件现在也是正片/)).toBeVisible();
    await files.getByLabel(CLIPS[0] + " 的用途").selectOption("");
    await page.getByRole("button", { name: "没对上的 2 个都当花絮" }).click();
    await page.getByRole("button", { name: "保存这 2 个对应" }).click();
    const clips = CLIPS.map((clip) => "tr:" + clip);
    await expect.poll(() => decisions).toEqual([
      { action: "resequence", mappings: Object.fromEntries(clips.map((c) => [c, []])), extras: clips },
    ]);

    const other = page.getByRole("region", { name: "下载里的另一部电影" });
    await expect(other).toContainText("劇場版 #1 【前編】.mkv");
    await other.getByRole("button", { name: "当作花絮" }).click();
    await expect.poll(() => decisions.length).toBe(2);
    expect(decisions[1]).toEqual({
      action: "resequence", mappings: { ["tr:" + FIRST]: [] }, extras: ["tr:" + FIRST],
    });
    await other.getByRole("button", { name: "收进《前篇》（2025）" }).click();
    await expect(page.getByText(/已收进《前篇》/)).toBeVisible();
    await expect(page.getByRole("link", { name: "打开那张片单" })).toHaveAttribute("href", "#/collections/first");
    await expect(other).toHaveCount(0);
    expect(shared).toEqual([
      { asset_id: "tr:" + FIRST, work_ref: { provider: "tmdb", kind: "movie", source_id: "900099" } },
    ]);
  } finally {
    await request.delete("/api/collections/" + id).catch(() => {});
  }
});
