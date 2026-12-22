import { expect, test } from "./fixtures";

test("片单选择百度子目录并监控，停止时只停止回传", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")) },
  })).json();
  await page.route("**/api/baidu/connection", route => route.fulfill({
    json: {connected: true, managed: true, folder: "/Baidu/Anime"},
  }));
  const base = "**/api/collections/" + collection.id + "/baidu";
  let started = false;
  let active = true;
  await page.route(base, route => {
    if (route.request().method() === "POST") {
      expect(route.request().postDataJSON()).toEqual({path: "星空", single: false, watch: true, subtitles: false});
      started = true;
    }
    return route.fulfill({ json: { configured: true, pcs: false, jobs: started ? [
      {id: "task", active, path: "星空", choices: [], count: 1, message: active ? "正在监控新增文件" : "已停止回传"},
    ] : [] } });
  });
  await page.route(base + "/files?*", route => route.fulfill({
    json: {items: [{name: "星空", is_dir: true, size: 0}]},
  }));
  await page.route(base + "/task", route => {
    expect(route.request().method()).toBe("DELETE");
    active = false;
    return route.fulfill({json: {}});
  });
  await page.goto("/#/collections/" + collection.id);
  await page.getByRole("button", { name: "片源与下载" }).click();
  await page.getByText("百度网盘", {exact: true}).click();
  await page.getByRole("button", {name: "浏览网盘"}).click();
  await page.getByLabel("百度网盘文件").selectOption("星空");
  await page.getByRole("button", {name: "导入并监控目录"}).click();
  await expect(page.getByText(/正在监控新增文件/)).toBeVisible();
  await page.getByRole("button", {name: "停止回传与监控"}).click();
  await expect(page.getByText(/已停止回传/)).toBeVisible();
});
