import { expect, test } from "@playwright/test";

test("日志与下载单的任务记录显示同一条中文重新检查动作", async ({
  page,
  request,
}) => {
  const response = await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" },
      keys: ["movie"],
    },
  });
  expect(response.ok()).toBe(true);
  const order = await response.json();
  const prefix = "/api/collections/" + order.id;
  expect((await request.post(prefix + "/retry")).ok()).toBe(true);
  await page.goto("/#/wall");
  await page
    .getByRole("navigation", { name: "主导航" })
    .getByRole("link", { name: "日志" })
    .click();
  const entry = page
    .getByRole("list", { name: "最近活动" })
    .getByRole("listitem")
    .filter({ hasText: "重新检查下载单" })
    .first();
  await expect(entry).toContainText("已安排重新检查下载、字幕和入库进度");
  await entry.getByRole("link", { name: order.work.title }).click();
  await page.getByRole("button", { name: "记录", exact: true }).click();
  await expect(page.getByText(/重新检查下载单/)).toBeVisible();
});
