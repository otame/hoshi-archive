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
    await page.getByRole("button", { name: "生成预览" }).click();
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
