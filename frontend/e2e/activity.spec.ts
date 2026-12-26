import { expect, test } from "./fixtures";

test("日志与片单的任务记录显示同一条中文重新检查动作", async ({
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
  // 用真实服务端缩小每页条数，创建和重新检查分在两页。
  const requests: URLSearchParams[] = [];
  await page.route("**/api/activity?**", async (route) => {
    const url = new URL(route.request().url());
    requests.push(new URLSearchParams(url.search));
    url.searchParams.set("limit", "1");
    await route.continue({ url: url.toString() });
  });
  await page.goto("/#/wall");
  await page
    .getByRole("navigation", { name: "主导航" })
    .getByRole("link", { name: "日志" })
    .click();
  const entry = page
    .getByRole("list", { name: "最近活动" })
    .getByRole("listitem")
    .filter({ hasText: "重新检查片单" })
    .first();
  await expect(entry).toContainText("已安排重新检查下载、字幕和入库进度");
  expect(requests.at(-1)?.get("scope")).toBe("key");
  const older = page.getByRole("button", { name: "更早记录" });
  await older.click();
  await expect(page.getByText("创建片单", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "下载", exact: true }).click();
  await expect(entry).toBeVisible();
  expect(requests.at(-1)?.get("category")).toBe("download");
  expect(requests.at(-1)?.has("before")).toBe(false);
  await older.click();
  await expect(page.getByText("创建片单", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "全部过程" }).click();
  await expect(entry).toBeVisible();
  expect(requests.at(-1)?.get("scope")).toBe("all");
  expect(requests.at(-1)?.has("before")).toBe(false);
  await entry.getByRole("link", { name: order.work.title }).click();
  await page.getByRole("button", { name: "记录", exact: true }).click();
  await expect(page.getByText(/重新检查片单/)).toBeVisible();
  expect(requests.some((q) => q.has("collection_id"))).toBe(false);
  const details = page.getByRole("checkbox", { name: "显示过程细节" });
  await details.check();
  await expect(older).toBeVisible();
  expect(requests.at(-1)?.get("collection_id")).toBe(order.id);
  expect(requests.at(-1)?.get("scope")).toBe("all");
  await older.click();
  await expect(page.locator(".history")).toContainText("创建片单");
  await expect(page.locator(".history")).not.toContainText("重新检查片单");
  await details.uncheck();
  await expect(page.locator(".history")).toContainText("重新检查片单");
});
