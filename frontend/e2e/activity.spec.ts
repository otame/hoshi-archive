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

test("导航角标点进待处理清单，能重试的当场重试，其余带到对应页面", async ({ page, request }) => {
  const created = await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" }, keys: ["movie"] },
  });
  const order = await created.json();
  const base = { poster: null, settings_section: null };
  let items = [
    { ...base, id: "collection:1", kind: "collection", collection_id: order.id, title: "卡住的电影", message: "后台任务待重试：磁盘空间不足", action: "retry" },
    { ...base, id: "upgrade:1", kind: "upgrade", collection_id: order.id, title: "洗到一半的剧", message: "只换上了 11/12 集", action: "open" },
    { ...base, id: "service:1", kind: "service", collection_id: null, title: "Plex 同步失败", message: "连不上 Plex", action: "settings", settings_section: "plex" },
  ];
  await page.route("**/api/pending", (route) =>
    route.fulfill({ json: { items, total: items.length } }),
  );
  const nav = page.getByRole("navigation", { name: "主导航" });
  const list = page.getByRole("region", { name: "待处理" });

  await page.goto("/#/wall");
  await expect(nav.locator(".nav-badge")).toHaveText("3");
  await nav.getByRole("link", { name: "日志" }).click();
  await expect(list.getByRole("listitem")).toHaveCount(3);
  await expect(page.getByRole("button", { name: /待处理\s*3/, pressed: true })).toBeVisible();

  const sent = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith(order.id + "/retry"));
  items = items.slice(1);
  await list.getByRole("button", { name: "重试：卡住的电影" }).click();
  await sent;
  await expect(list.getByRole("listitem")).toHaveCount(2);
  await expect(list).toContainText("卡住的电影：已安排重新检查");

  // 手机宽度下长说明折行，不横向滚动。
  await page.setViewportSize({ width: 390, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

  await list.getByRole("button", { name: "去设置：Plex 同步失败" }).click();
  await expect(page).toHaveURL(/#\/settings\?section=plex/);
  await page.goBack();
  await list.getByRole("button", { name: "去处理：洗到一半的剧" }).click();
  await expect(page).toHaveURL(new RegExp("#/collections/" + order.id));

  // 清空以后角标消失，点「日志」回到日志本身。
  items = [];
  await page.goto("/#/wall");
  await page.reload();
  await expect(nav.locator(".nav-badge")).toHaveCount(0);
  await nav.getByRole("link", { name: "日志" }).click();
  await expect(page.getByRole("list", { name: "最近活动" })).toBeVisible();
});
