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
