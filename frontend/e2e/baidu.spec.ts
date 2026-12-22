import { expect, test } from "./fixtures";

test("片单选择百度子目录并监控，停止时只停止回传", async ({ page, request }) => {
  const collection = await (await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys: Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")) },
  })).json();
  let configRequests = 0;
  await page.route("**/api/baidu/connection", route => {
    configRequests++;
    return route.fulfill({json: {connected: true, managed: true, folder: "/Baidu/Anime"}});
  });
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
  await expect(page.getByText("配置百度网盘连接")).toHaveCount(0);
  await expect(page.getByLabel("OpenList 令牌")).toHaveCount(0);
  await page.getByLabel("百度网盘文件").selectOption("星空");
  await page.getByRole("button", {name: "导入并监控目录"}).click();
  await expect(page.getByText(/正在监控新增文件/)).toBeVisible();
  await page.getByRole("button", {name: "停止回传与监控"}).click();
  await expect(page.getByText(/已停止回传/)).toBeVisible();
  expect(configRequests).toBe(0);
});

test("百度和 115 并列管理，测试不保存，换地址不带令牌，断开只影响百度", async ({page}) => {
  const url = "http://openlist:5244";
  const folder = "/Baidu/Anime";
  let connected = false;
  await page.route("**/api/settings", async route => {
    const settings = await (await route.fetch()).json();
    await route.fulfill({json: {...settings, mode: "live"}});
  });
  await page.route("**/api/openlist", route => {
    expect(route.request().method()).toBe("GET");
    return route.fulfill({json: {connected: true, url, folder: "/115/AnimeBD"}});
  });
  await page.route("**/api/baidu/connection", route => {
    if (route.request().method() === "PUT") {
      expect(route.request().postDataJSON()).toEqual({url, folder, token: "fictional"});
      connected = true;
    }
    if (route.request().method() === "DELETE") connected = false;
    return route.fulfill({json: connected ? {connected, url, folder} : {connected}});
  });
  await page.route("**/api/baidu/connection/test", route => {
    expect(route.request().postDataJSON()).toEqual({url, folder, token: "fictional"});
    return route.fulfill({json: {connected: true}});
  });
  await page.goto("/#/settings?section=download&panel=baidu");
  const card = page.locator("#settings-panel-baidu");
  await expect(card).toBeInViewport();
  const address = card.getByLabel("OpenList 地址");
  const token = card.getByLabel("OpenList 令牌", {exact: true});
  await address.fill(url);
  await token.fill("fictional");
  const check = card.getByRole("button", {name: /测试/});
  await check.click();
  await expect(card.getByRole("status")).toContainText("基于未保存更改");
  expect(connected).toBe(false);
  const save = page.getByRole("button", {name: "保存设置"});
  await save.click();
  await expect(card.locator(".pill")).toHaveText("已验证");
  await expect(token).toHaveValue("");
  await token.fill("discard-me");
  await address.fill("http://new.invalid");
  await expect(token).toHaveValue("");
  await expect(check).toBeDisabled();
  await save.click();
  await expect(token).toBeFocused();
  page.once("dialog", dialog => dialog.accept());
  await card.getByRole("button", {name: /断开/}).click();
  await expect(address).toHaveValue("");
  await expect(page.locator("#settings-panel-openlist").getByLabel("OpenList 地址")).toHaveValue(url);
  await expect(page.getByRole("group", { name: "未保存的更改" })).toHaveCount(0);
});

test("百度复用 115 时只读展示，断开前提示且两张卡片同步更新", async ({ page }) => {
  let connected = true;
  await page.route("**/api/settings", async route => {
    const settings = await (await route.fetch()).json();
    await route.fulfill({json: {...settings, mode: "live"}});
  });
  await page.route("**/api/openlist", route => {
    if (route.request().method() === "DELETE") connected = false;
    return route.fulfill({json: {connected, url: connected ? "http://openlist:5244" : ""}});
  });
  await page.route("**/api/baidu/connection", route => route.fulfill({
    json: {connected, managed: true, uses_115: true, folder: "/Baidu/Anime"},
  }));
  await page.goto("/#/settings?section=download&panel=baidu");
  const baidu = page.locator("#settings-panel-baidu");
  await expect(baidu).toContainText("复用 115");
  await expect(baidu.locator("input")).toHaveCount(0);
  await expect(baidu.locator(".pill")).toHaveText("已配置");
  page.once("dialog", async dialog => {
    expect(dialog.message()).toContain("115 和百度网盘");
    await dialog.accept();
  });
  await page.getByRole("button", {name: /断开 OpenList · 115/}).click();
  await expect(baidu.locator(".pill")).toHaveText("运行异常");
  await expect(page.locator("#settings-panel-openlist .pill")).toHaveText("未配置");
});
