import { expect, test } from "./fixtures";

test("目录设置说明入库后的清理方式，移除保种写入选项", async ({ page }) => {
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "目录与入库" }).click();
  await expect(page.getByRole("textbox", { name: "下载目录", exact: true })).toBeVisible();
  const tracking = page.getByRole("textbox", { name: "追番目录", exact: true });
  await expect(tracking).toHaveValue("");
  await expect(tracking).toHaveAttribute("placeholder", /留空则与 Plex 剧集库目录相同/);
  await expect(page.getByText(/RSS 追番订阅的单集下载完成后整理到追番目录/)).toBeVisible();
  // 左侧标题下不再显示“已配置 N / 5 项连接”
  await expect(page.getByText(/项连接/)).toHaveCount(0);
  await expect(page.getByText(/入库并校验后.*删除对应的源文件/)).toBeVisible();
  await expect(page.getByRole("combobox", { name: "写入方式" })).toHaveCount(0);
});

test("API 草稿可直接测试，密钥有独立显示开关", async ({ page }) => {
  await page.goto("/#/settings");
  const field = page.getByLabel("TMDB API Key / Read Access Token", { exact: true });
  await field.fill("example-credential-not-stored");
  await expect(field).toHaveAttribute("type", "password");
  await expect(field).toHaveAttribute("autocomplete", "off");
  await page
    .getByRole("button", { name: "显示TMDB API Key / Read Access Token" })
    .click();
  await expect(field).toHaveAttribute("type", "text");
  const captured = page.waitForRequest(
    (req) =>
      req.url().endsWith("/api/settings/test") && req.method() === "POST",
  );
  await page.getByRole("button", { name: "测试 TMDB", exact: true }).click();
  expect((await captured).postDataJSON()).toEqual({
    service: "tmdb",
    draft: { tmdb_token: "example-credential-not-stored" },
  });
  await expect(
    page.getByText("本地演示连接正常", { exact: false }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "保存设置" })).toBeEnabled();
  await page.reload();
  await expect(field).toHaveValue("");
  await expect(
    page.getByRole("button", { name: "关于", exact: true }),
  ).toHaveCount(0);
  await expect(page.getByText("已启用真实服务", { exact: true })).toHaveCount(
    0,
  );
  const qb = page.locator("section").filter({
    has: page.getByRole("heading", { name: "qBittorrent", exact: true }),
  });
  await expect(qb.locator("input")).toHaveCount(2);
  await expect(qb.getByLabel("qBittorrent API Key", { exact: true })).toBeVisible();
});

test("Bangumi 账号并在「连接」页里，不再单独占一个分类", async ({ page }) => {
  await page.goto("/#/settings");
  await expect(
    page.getByRole("navigation", { name: "设置分类" }).getByRole("button", { name: /Bangumi/ }),
  ).toHaveCount(0);
  const bangumi = page.locator("section").filter({
    has: page.getByRole("heading", { name: "Bangumi 账号", exact: true }),
  });
  await expect(bangumi.getByLabel("Bangumi 个人令牌", { exact: true })).toBeVisible();
  await expect(
    bangumi.getByRole("checkbox", { name: /Plex 看完一集，在 Bangumi 标为看过/ }),
  ).toBeVisible();
  await expect(bangumi.getByRole("button", { name: "测试 Bangumi 连接" })).toBeVisible();
  // 旧链接 ?section=bangumi 落到「连接」页
  await page.goto("/#/settings?section=bangumi");
  await page.reload();
  await expect(page.getByRole("button", { name: "连接", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(bangumi).toBeInViewport();
});

test("网络代理用一个按钮检测全部站点，并带上未保存的地址", async ({ page }) => {
  await page.route("**/api/settings/test-sites", (route) =>
    route.fulfill({
      json: {
        items: [
          { service: "bangumi", label: "Bangumi", ok: true, message: "连通", route: "代理", ms: 420 },
          {
            service: "mikan",
            label: "Mikan（蜜柑计划）",
            ok: false,
            message: "来源转向其他主机（evil.example），请核对配置的服务地址",
            route: "代理",
            ms: 1300,
          },
          { service: "anibt", label: "AniBT", ok: true, message: "连通", route: "代理", ms: 800 },
        ],
      },
    }),
  );
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "网络代理", exact: true }).click();
  await page.getByRole("combobox", { name: "代理模式" }).selectOption("custom");
  await page
    .getByLabel("HTTP(S) 代理地址", { exact: true })
    .fill("http://lan-proxy:8080");
  await expect(page.getByRole("checkbox", { name: "AniBT", exact: true })).toBeChecked();
  await expect(
    page.getByRole("checkbox", { name: "AnimeGarden", exact: true }),
  ).toBeChecked();
  await page.getByRole("checkbox", { name: "TMDB", exact: true }).check();
  // 旧的逐站测试按钮合并成一个。
  await expect(page.getByRole("button", { name: /^测试网络|^测试 Nyaa|^测试动漫花园/ })).toHaveCount(0);
  const captured = page.waitForRequest((req) =>
    req.url().endsWith("/api/settings/test-sites"),
  );
  await page.getByRole("button", { name: "一键测试全部站点" }).click();
  const draft = (await captured).postDataJSON().draft;
  expect(draft.proxy_url).toBe("http://lan-proxy:8080");
  expect(draft.proxy_services).toEqual([
    "bangumi",
    "nyaa",
    "dmhy",
    "mikan",
    "anibt",
    "animegarden",
    "tmdb",
  ]);
  await expect(page.getByText("2 个正常 · 1 个异常", { exact: true })).toBeVisible();
  const rows = page.getByRole("list", { name: "站点检测结果" }).getByRole("listitem");
  await expect(rows).toHaveCount(3);
  // 异常站点排在最前，并写明原因。
  await expect(rows.first()).toContainText("Mikan（蜜柑计划）");
  await expect(rows.first()).toContainText("异常");
  await expect(rows.first()).toContainText("evil.example");
  await expect(rows.nth(1)).toContainText("代理 · 0.4 秒");
  await expect(page.getByRole("button", { name: "重新检测" })).toBeEnabled();
  await page.reload();
  await page.getByRole("button", { name: "网络代理", exact: true }).click();
  await expect(page.getByRole("combobox", { name: "代理模式" })).toHaveValue(
    "inherit",
  );
  await expect(
    page.request.get("/licenses.html").then((r) => r.status()),
  ).resolves.toBe(200);
});

test("媒体服务器设置展示 Plex 媒体库列表并可保存分库默认片源", async ({ page }) => {
  await page.route("**/api/plex/status", (route) =>
    route.fulfill({
      json: {
        state: "ready",
        syncing: false,
        updated: 1790000000,
        counts: { sections: 2, works: 42, episodes: 512 },
        sections: [
          { key: "1", title: "BD 番剧库", type: "show", locations: ["/media/TV Shows"] },
          { key: "2", title: "当季追番", type: "show", locations: ["/media/Bangumi"] },
        ],
        message: "",
      },
    }),
  );
  let savedPatch: Record<string, unknown> | null = null;
  await page.route("**/api/settings", async (route) => {
    if (route.request().method() === "PUT") {
      savedPatch = route.request().postDataJSON();
      const res = await route.fetch();
      const data = await res.json();
      await route.fulfill({
        response: res,
        json: { ...data, plex_section_tiers: savedPatch?.plex_section_tiers || {} },
      });
      return;
    }
    await route.continue();
  });

  await page.goto("/#/settings?section=plex");
  const rules = page.locator(".plex-sections");
  await expect(rules).toBeVisible();
  await expect(rules).toContainText("BD 番剧库");
  await expect(rules).toContainText("当季追番");

  // 改回原值后应不再提示未保存的更改（P2-18）
  await page.getByLabel("BD 番剧库 默认片源").selectOption("bd");
  await expect(page.locator(".settings-summary")).toHaveText("有未保存的更改");
  await page.getByLabel("BD 番剧库 默认片源").selectOption("auto");
  await expect(page.locator(".settings-summary")).toHaveCount(0);

  await page.getByLabel("BD 番剧库 默认片源").selectOption("bd");
  await page.getByLabel("当季追番 默认片源").selectOption("web");
  await page.getByRole("button", { name: "保存设置" }).click();
  await expect(page.getByText("设置已保存")).toBeVisible();
  expect(savedPatch?.plex_section_tiers).toEqual({ "1": "bd", "2": "web" });

  // 修改 Plex 服务器地址草稿时应冻结旧媒体库下拉框，防止把旧库规则带入新服务器（P2-17）
  await page.getByLabel("Plex 服务器地址").fill("http://192.168.1.99:32400");
  await expect(page.getByLabel("BD 番剧库 默认片源")).toBeDisabled();
  await expect(rules).toContainText("检测到 Plex 服务器地址变更");
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("整理命名：剧集与电影文件夹格式可选，文件名模板实时预览、校验并保存", async ({ page }) => {
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "目录与入库" }).click();
  const folder = page.getByRole("combobox", { name: "剧集文件夹" });
  const template = page.getByRole("textbox", { name: "单集文件名" });
  const tvPreview = page.getByRole("list", { name: "剧集命名预览" });
  await expect(folder).toHaveValue("title");
  await expect(tvPreview).toContainText("星轨档案/S01/S01E03 - 星轨档案 (2023).mkv");

  const movieFolder = page.getByRole("combobox", { name: "电影文件夹" });
  const movieTemplate = page.getByRole("textbox", { name: "电影文件名" });
  const moviePreview = page.getByRole("list", { name: "电影命名预览" });
  await expect(movieFolder).toHaveValue("title");
  await expect(movieTemplate).toHaveValue("{{title}}");
  await expect(moviePreview).toContainText("星轨档案 剧场版/星轨档案 剧场版.mkv");

  await folder.selectOption("title_year_id");
  await expect(tvPreview).toContainText("星轨档案 (2023) {tmdb-900001}/S01/");

  await template.fill("{{title}}");
  await expect(
    page.getByRole("alert").filter({ hasText: "季集编号" }),
  ).toBeVisible();
  await template.fill("{{title}} - ");
  await page
    .getByRole("list", { name: "剧集可用变量" })
    .getByRole("button", { name: "{{season_episode}}", exact: true })
    .click();
  await expect(template).toHaveValue("{{title}} - {{season_episode}}");
  await expect(tvPreview).toContainText(
    "星轨档案 (2023) {tmdb-900001}/S01/星轨档案 - S01E03.mkv",
  );

  await movieFolder.selectOption("title_year_id");
  await expect(moviePreview).toContainText(
    "星轨档案 剧场版 (2025) {tmdb-900002}/星轨档案 剧场版.mkv",
  );
  await movieTemplate.fill("movie");
  await expect(
    page.getByRole("alert").filter({ hasText: "相同的文件名" }),
  ).toBeVisible();
  await movieTemplate.fill("{{title}} (");
  await page
    .getByRole("list", { name: "电影可用变量" })
    .getByRole("button", { name: "{{year}}", exact: true })
    .click();
  await expect(movieTemplate).toHaveValue("{{title}} ({{year}}");
  await movieTemplate.fill("{{title}}{% if year %} ({{year}}){% endif %}");
  await expect(moviePreview).toContainText(
    "星轨档案 剧场版 (2025) {tmdb-900002}/星轨档案 剧场版 (2025).mkv",
  );

  await page.getByRole("button", { name: "保存设置" }).click();
  await expect(page.getByText("设置已保存")).toBeVisible();
  await page.reload();
  await page.getByRole("button", { name: "目录与入库" }).click();
  await expect(folder).toHaveValue("title_year_id");
  await expect(template).toHaveValue("{{title}} - {{season_episode}}");
  await expect(movieFolder).toHaveValue("title_year_id");
  await expect(movieTemplate).toHaveValue(
    "{{title}}{% if year %} ({{year}}){% endif %}",
  );

  // Put the defaults back for the other specs sharing this server.
  await folder.selectOption("title");
  await page.getByRole("button", { name: "恢复默认单集文件名" }).click();
  await expect(template).toHaveValue(/^\{\{season_episode\}\} - \{\{title\}\}/);
  await expect(tvPreview).toContainText("星轨档案/S01/S01E03 - 星轨档案 (2023).mkv");
  await movieFolder.selectOption("title");
  await page.getByRole("button", { name: "恢复默认电影文件名" }).click();
  await expect(movieTemplate).toHaveValue("{{title}}");
  await expect(moviePreview).toContainText("星轨档案 剧场版/星轨档案 剧场版.mkv");
  await page.getByRole("button", { name: "保存设置" }).click();
  await expect(page.getByText("设置已保存")).toBeVisible();
});
