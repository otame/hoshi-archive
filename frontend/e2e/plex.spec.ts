import { expect, test } from "@playwright/test";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";

test("连接 Plex 后按实际季度标记海报，并筛选已下载和未下载", async ({ page, request }) => {
  const server = createServer((req, res) => {
    const url = new URL(req.url!, "http://127.0.0.1");
    if (req.headers["x-plex-token"] !== "local-only-test") {
      res.writeHead(401).end();
      return;
    }
    const media = [{ Part: [{ id: 1 }] }];
    const body = url.pathname === "/library/sections"
      ? { size: 1, Directory: [{ type: "show", key: "1" }] }
      : url.searchParams.get("type") === "2"
        ? { size: 1, Metadata: [{ ratingKey: "1", title: "归档别名", Guid: [{id: "tmdb://900001"}] }] }
        : { size: 1, Metadata: [{ ratingKey: "7", grandparentRatingKey: "1", parentIndex: 1, index: 7, Media: media }] };
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ MediaContainer: body }));
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    await page.goto("/#/settings");
    await page.getByRole("button", { name: "媒体服务器", exact: true }).click();
    await page.getByLabel("Plex 服务器地址", { exact: true }).fill("http://127.0.0.1:" + (server.address() as AddressInfo).port);
    await page.getByLabel("Plex 访问令牌", { exact: true }).fill("local-only-test");
    await page.getByRole("button", { name: "测试 Plex 连接" }).click();
    await expect(page.getByText("Plex 连接成功，可读取 1 个电影和剧集库")).toBeVisible();
    await page.getByRole("button", { name: "保存设置" }).click();
    await expect(page.getByRole("heading", { name: "媒体库索引" })).toBeVisible();
    await expect(page.getByText(/上次同步.*1 部作品.*1 集剧集/)).toBeVisible();
    await page.getByRole("link", { name: "首页", exact: true }).click();
    await page.getByRole("button", { name: /^筛选条件/ }).click();
    await page.getByLabel("年份", { exact: true }).selectOption("2023");
    await page.getByRole("button", { name: "全年", exact: true }).click();
    await page.getByLabel("Plex 下载状态").selectOption("yes");
    await expect(page.locator(".wall-posters .poster h3")).toHaveText(["轨道来信", "星轨档案"]);
    await expect(page.getByRole("img", {name: "Plex 已下载本季度 1 集"})).toHaveCount(2);
    await page.getByLabel("Plex 下载状态").selectOption("no");
    await expect(page.locator(".wall-posters .poster h3")).toHaveText(["星路观察局"]);
    await expect(page.locator(".plex-check")).toHaveCount(0);
  } finally {
    await request.put("/api/settings", {data:{plex_url:"", plex_token:""}});
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
});
