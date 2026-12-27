import { expect, test } from "./fixtures";

const dock = (page: import("@playwright/test").Page) =>
  page.getByRole("group", { name: "未保存的更改" });

test("4 组 10 个分区：侧栏分组、地址同步分区与卡片，旧链接和别名都能落到新分区", async ({ page }) => {
  await page.goto("/#/settings");
  const nav = page.getByRole("navigation", { name: "设置分类" });
  await expect(nav.getByRole("heading")).toHaveText(["基础配置", "媒体同步", "获取规则", "系统"]);
  await expect(nav.getByRole("button")).toHaveText([
    "元数据",
    "下载与字幕",
    "目录与入库",
    "媒体服务器",
    "海报墙与收藏",
    "新番追更",
    "片源偏好与洗版",
    "网络代理",
    "系统更新",
    "账户管理",
  ]);
  // 左侧不再显示「已配置 N / 5 项连接」
  await expect(page.getByText(/项连接/)).toHaveCount(0);
  await expect(nav.getByRole("button", { name: "元数据", exact: true })).toHaveAttribute("aria-pressed", "true");

  // 换分区只改地址，表单不卸载：没保存的输入还在。
  const tmdb = page.getByLabel("TMDB API Key / Read Access Token", { exact: true });
  await tmdb.fill("draft-kept-across-sections");
  await nav.getByRole("button", { name: "下载与字幕" }).click();
  await expect(page).toHaveURL(/#\/settings\?section=download$/);
  await expect(page.getByRole("heading", { name: "qBittorrent", exact: true })).toBeVisible();
  await expect(nav.getByRole("button", { name: "元数据", exact: true })).toHaveAttribute(
    "aria-description",
    /未保存/,
  );
  await page.goBack();
  await expect(page.getByRole("heading", { name: "TMDB", exact: true })).toBeVisible();
  await expect(tmdb).toHaveValue("draft-kept-across-sections");
  await expect(dock(page)).toContainText("1 项更改未保存");
  await expect(dock(page)).toContainText("元数据");
  await dock(page).getByRole("button", { name: "撤销更改" }).click();
  await expect(dock(page)).toHaveCount(0);

  for (const [link, name] of [
    ["?section=plex", "媒体服务器"],
    ["?section=media", "媒体服务器"],
    ["?section=tracking", "新番追更"],
    ["?section=bangumi", "海报墙与收藏"],
    ["?section=connections", "元数据"],
    ["?section=paths", "目录与入库"],
    ["?section=downloads", "下载与字幕"],
    ["?section=nonsense", "元数据"],
  ]) {
    await page.goto("/#/settings" + link);
    await expect(nav.getByRole("button", { name, exact: true })).toHaveAttribute("aria-pressed", "true");
  }
  // 旧的「海报墙更新」链接落到海报墙与收藏，并滚到年度目录那张卡。
  await page.goto("/#/settings?section=catalog");
  await expect(nav.getByRole("button", { name: "海报墙与收藏" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator("#settings-panel-catalog")).toBeInViewport();
  await expect(page.getByText("公共内容 · 无需 Bangumi 账号")).toBeVisible();

  // 带 panel 时展开折叠中的命名区并滚动过去。
  await page.goto("/#/settings?section=library&panel=naming");
  await expect(page.getByRole("list", { name: "剧集命名预览" })).toBeVisible();
  await expect(page.getByRole("list", { name: "电影命名预览" })).toBeVisible();
  await expect(page.locator("#settings-panel-naming")).toBeInViewport();
  // 卡片里的只读跳转直接换分区。
  await page.goto("/#/settings?section=download");
  await page.locator("#settings-panel-qbittorrent").getByRole("link", { name: "新番追更" }).click();
  await expect(page).toHaveURL(/section=tracking&panel=filters/);
  await expect(page.getByLabel("全局排除正则")).toBeVisible();
});

test("目录与入库：目录、路径映射、命名和入库后的清理依次排列，命名默认折叠但看得到预览", async ({ page }) => {
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "目录与入库" }).click();
  await expect(page.locator("[data-panel]")).toHaveCount(4);
  expect(
    await page.locator("[data-panel]").evaluateAll((all) => all.map((el) => el.getAttribute("data-panel"))),
  ).toEqual(["roots", "mappings", "naming", "cleanup"]);
  await expect(page.getByRole("textbox", { name: "下载目录", exact: true })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "剧集库目录", exact: true })).toBeVisible();
  await expect(page.getByLabel("字体目录", { exact: true })).toHaveValue(/Fonts$/);
  await expect(page.getByText("ffprobe 可执行文件")).toHaveCount(0);
  const tracking = page.getByRole("textbox", { name: "追番目录", exact: true });
  await expect(tracking).toHaveValue("");
  await expect(tracking).toHaveAttribute("placeholder", /留空则与剧集库目录相同/);
  await expect(page.getByText(/Plex 侧对应路径：未设置/)).toBeVisible();
  await expect(page.getByText(/RSS 追番订阅的单集下载完成后整理到追番目录/)).toBeVisible();
  await expect(page.getByText(/入库并校验后.*删除对应的源文件/)).toBeVisible();
  await expect(page.getByRole("combobox", { name: "写入方式" })).toHaveCount(0);
  // 命名折叠时只露出预览，展开后才是格式和模板。
  await expect(page.getByRole("combobox", { name: "剧集文件夹" })).toHaveCount(0);
  await expect(page.locator(".naming-peek").first()).toContainText("星轨档案/S01/S01E03 - 星轨档案 (2023).mkv");
  await page.getByRole("button", { name: "展开剧集命名" }).click();
  await expect(page.getByRole("combobox", { name: "剧集文件夹" })).toBeVisible();
});

test("API 草稿可直接测试，密钥有独立显示开关，测试结果标明基于未保存更改", async ({ page }) => {
  await page.goto("/#/settings");
  const field = page.getByLabel("TMDB API Key / Read Access Token", { exact: true });
  await field.fill("example-credential-not-stored");
  await expect(field).toHaveAttribute("type", "password");
  await expect(field).toHaveAttribute("autocomplete", "off");
  await page.getByRole("button", { name: "显示TMDB API Key / Read Access Token" }).click();
  await expect(field).toHaveAttribute("type", "text");
  const captured = page.waitForRequest(
    (req) => req.url().endsWith("/api/settings/test") && req.method() === "POST",
  );
  await page.getByRole("button", { name: "测试 TMDB", exact: true }).click();
  expect((await captured).postDataJSON()).toEqual({
    service: "tmdb",
    draft: { tmdb_token: "example-credential-not-stored" },
  });
  const card = page.locator("#settings-panel-tmdb");
  await expect(card.getByRole("status")).toContainText("本地演示连接正常");
  await expect(card.getByRole("status")).toContainText("基于未保存更改");
  // 头部标记按已保存的配置：还没保存过凭据，「未配置」排在「已验证」前面。
  await expect(card.locator(".pill")).toHaveText("未配置");
  await expect(page.getByRole("button", { name: "保存设置" })).toBeEnabled();
  await page.reload();
  await expect(field).toHaveValue("");
  await expect(page.getByRole("button", { name: "关于", exact: true })).toHaveCount(0);
  await expect(page.getByText("已启用真实服务", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "下载与字幕" }).click();
  const qb = page.locator("section").filter({
    has: page.getByRole("heading", { name: "qBittorrent", exact: true }),
  });
  await expect(qb.locator("input")).toHaveCount(2);
  await expect(qb.getByLabel("qBittorrent API Key", { exact: true })).toBeVisible();
  // 只读跳转：路径映射与追番分类。
  await expect(qb.getByRole("link", { name: "目录与入库" })).toHaveAttribute(
    "href",
    "#/settings?section=library&panel=mappings",
  );
  // 下载与字幕分三段，公开源说明在片源索引器一段。
  await expect(page.locator(".settings-subhead")).toHaveText(["下载器", "片源索引器", "在线字幕"]);
  await expect(page.getByText(/U2 只用于手动搜索，不参与自动洗版/)).toBeVisible();
  await expect(page.getByRole("button", { name: "账号登录" })).toHaveCount(0);
  // 115 云下载只在实际运行模式出现。
  await expect(page.getByLabel("OpenList 地址")).toHaveCount(0);
});

test("U2 账号登录失效后改用 Cookie，登录凭据不会进设置草稿", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await page.route("**/api/settings", async route => {
    const original = await (await route.fetch()).json();
    await route.fulfill({ json: { ...original, mode: "live" } });
  });
  let images = 0;
  await page.route("**/api/u2/captcha", route => route.fulfill({ json: {
    challenge_id: "demo-challenge-" + ++images,
    image: "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==",
  } }));
  await page.route("**/api/u2", async route => {
    if (route.request().method() !== "PUT") return route.fulfill({ json: { connected: false } });
    const body = route.request().postDataJSON();
    return route.fulfill({ json: { connected: true, method: body.method, username: "示例账号" } });
  });
  await page.route("**/api/u2/test", route => route.fulfill({
    status: 409, json: { code: "AUTH_REQUIRED", detail: "U2 登录已失效" },
  }));
  await page.goto("/#/settings?section=download&panel=u2");
  const card = page.locator("#settings-panel-u2");
  await card.getByRole("button", { name: "账号登录" }).click();
  await expect(card.getByRole("img", { name: "U2 验证码" })).toBeVisible();
  await expect(card.getByLabel("U2 邮箱")).toBeFocused();
  await card.getByRole("button", { name: "换一张" }).click();
  await expect(card.getByLabel("图片验证码")).toBeFocused();
  await card.getByLabel("U2 邮箱").fill("example@example.invalid");
  await card.getByLabel("U2 密码").fill("fictional-password");
  await card.getByLabel("图片验证码").fill("abcd");
  await card.getByLabel("两步验证码").fill("123456");
  await expect(dock(page)).toHaveCount(0);
  const login = card.getByRole("button", { name: "登录 U2", exact: true });
  const account = page.waitForRequest("**/api/u2");
  await login.click();
  expect((await account).postDataJSON()).toEqual({
    method: "account", email: "example@example.invalid", password: "fictional-password",
    challenge_id: "demo-challenge-2", captcha: "abcd", otp: "123456",
  });
  await expect(card).toContainText("示例账号 · 账号登录");
  await expect(card.getByLabel("U2 密码")).toHaveCount(0);
  await card.getByRole("button", { name: "测试 U2" }).click();
  await expect(card.locator(".pill")).toHaveText("登录已过期");
  await card.getByRole("button", { name: "Cookie 登录" }).click();
  await expect(card.getByLabel("U2 Cookie")).toBeFocused();
  await card.getByLabel("U2 Cookie").fill("uid=example");
  await expect(dock(page)).toHaveCount(0);
  const cookie = page.waitForRequest("**/api/u2");
  await login.click();
  expect((await cookie).postDataJSON()).toEqual({ method: "cookie", cookie: "uid=example" });
  await expect(card).toContainText("示例账号 · Cookie 登录");
  page.once("dialog", dialog => dialog.accept());
  await card.getByRole("button", { name: "解除绑定" }).click();
  await expect(card.locator(".pill")).toHaveText("未登录");
});

test("U2 保种设置换方式时只提交当前阈值", async ({ page }) => {
  await page.goto("/#/settings?section=download&panel=u2");
  const card = page.locator("#settings-panel-u2");
  const retention = card.getByLabel("U2 保种方式");
  // U2 只有直连一种方式，卡片里不再有连接方式和索引器的输入。
  await expect(card.locator("select")).toHaveCount(1);
  await expect(retention).toHaveValue("keep_seeding");
  await retention.selectOption("ratio");
  await card.getByLabel("目标分享率").fill("0");
  await retention.selectOption("hours");
  await card.getByLabel("保种时长（小时）").fill("168");
  const save = page.waitForRequest(req => req.url().endsWith("/api/settings") && req.method() === "PUT");
  await dock(page).getByRole("button", { name: "保存设置" }).click();
  expect((await save).postDataJSON()).toEqual({ u2_retention: "hours", u2_seed_hours: "168" });
  await expect(page.getByText("设置已保存")).toBeVisible();
  await page.reload();
  await expect(retention).toHaveValue("hours");
  await expect(card.getByLabel("保种时长（小时）")).toHaveValue("168");
});

test("每张服务卡各自保留测试结果，只在影响它的字段改动时失效，失败时侧栏标出异常", async ({ page }) => {
  // 当作两项凭据都已保存，头部标记才会在「已配置」「已验证」「测试失败」之间变化。
  await page.route("**/api/settings", async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const original = await (await route.fetch()).json();
    await route.fulfill({
      json: { ...original, configured: { ...original.configured, tmdb_token: true, tvdb_key: true } },
    });
  });
  await page.route("**/api/settings/test", async (route) => {
    const { service } = route.request().postDataJSON();
    await route.fulfill({
      json:
        service === "tvdb"
          ? { ok: false, message: "TheTVDB 授权失败" }
          : { ok: true, message: service + " 授权有效" },
    });
  });
  await page.goto("/#/settings");
  const tmdb = page.locator("#settings-panel-tmdb");
  const tvdb = page.locator("#settings-panel-tvdb");
  await tmdb.getByRole("button", { name: "测试 TMDB" }).click();
  await expect(tmdb.getByRole("status")).toHaveText("tmdb 授权有效");
  await expect(tmdb.locator(".pill")).toHaveText("已验证");
  await tvdb.getByRole("button", { name: "测试 TheTVDB" }).click();
  await expect(tvdb.getByRole("status")).toHaveText("TheTVDB 授权失败");
  await expect(tvdb.locator(".pill")).toHaveText("测试失败");
  // 测另一张卡不会清掉这张卡的结果。
  await expect(tmdb.getByRole("status")).toHaveText("tmdb 授权有效");
  const nav = page.getByRole("navigation", { name: "设置分类" });
  await expect(nav.getByRole("button", { name: "元数据", exact: true })).toHaveAttribute("aria-description", "有异常");
  // 改 TheTVDB 的字段只清 TheTVDB 的结果。
  await tvdb.getByLabel("API Key", { exact: true }).fill("new-key");
  await expect(tvdb.getByRole("status")).toHaveCount(0);
  await expect(tvdb.locator(".pill")).toHaveText("已配置");
  await expect(tmdb.getByRole("status")).toHaveText("tmdb 授权有效");
  // 切到别的分区再回来，结果还在（本次打开设置页期间保留）。
  await nav.getByRole("button", { name: "网络代理" }).click();
  // 改代理会让走代理的服务重新测试。
  await page.getByRole("checkbox", { name: "TMDB", exact: true }).check();
  await nav.getByRole("button", { name: "元数据", exact: true }).click();
  await expect(tmdb.getByRole("status")).toHaveCount(0);
  await expect(tmdb.locator(".pill")).toHaveText("已配置");
});

test("海报墙与收藏：公共目录、个人账号、观看进度回写三张卡", async ({ page }) => {
  await page.goto("/#/settings?section=bangumi");
  await expect(page.locator("[data-panel]")).toHaveCount(3);
  const account = page.locator("section").filter({
    has: page.getByRole("heading", { name: "Bangumi 账号", exact: true }),
  });
  await expect(account.getByLabel("Bangumi 个人令牌", { exact: true })).toBeVisible();
  await expect(account.getByRole("button", { name: "测试 Bangumi 连接" })).toBeVisible();
  const watched = page.locator("#settings-panel-watched");
  await expect(
    watched.getByRole("checkbox", { name: /Plex 看完一集，在 Bangumi 标为看过/ }),
  ).toBeVisible();
  await expect(watched).toContainText("未连接 Plex");
  await expect(watched.getByRole("link", { name: "媒体服务器" })).toHaveAttribute(
    "href",
    "#/settings?section=plex&panel=connection",
  );
  // 海报墙间隔并入底部统一保存，没有单独的「保存间隔」。
  await expect(page.getByRole("button", { name: "保存间隔" })).toHaveCount(0);
});

test("新番追更：季度完结处理默认关闭，打开保存后列出各部追番什么时候处理", async ({ page, request }) => {
  try {
    await page.goto("/#/settings?section=tracking&panel=season_end");
    const card = page.locator("#settings-panel-season_end");
    await expect(card).toBeInViewport();
    const toggle = card.getByRole("checkbox", { name: /自动处理下完的追番/ });
    await expect(toggle).not.toBeChecked();
    await expect(card).toContainText("1、4、7、10 月 1 日");
    await expect(card.getByRole("status")).toContainText("未开启");
    await toggle.check();
    const settingsRequests: string[] = [];
    page.on("request", (req) => {
      if (req.url().endsWith("/api/settings")) settingsRequests.push(req.method());
    });
    await expect(dock(page)).toContainText("1 项更改未保存");
    await dock(page).getByRole("button", { name: "保存设置" }).click();
    await expect(page.getByText("设置已保存")).toBeVisible();
    await expect(card.getByRole("status")).not.toContainText("未开启");
    await expect(card.getByRole("status")).toContainText(/目前没有下完的追番|部已下完/);
    expect(settingsRequests).toEqual(["PUT"]);
  } finally {
    await request.put("/api/settings", { data: { tracking_season_end: false } });
  }
});

test("执行类按钮只在相关字段未保存时禁用，并写明原因", async ({ page }) => {
  await page.goto("/#/settings?section=bangumi");
  const run = page.getByRole("button", { name: "立即更新", exact: true });
  await expect(run).toBeEnabled();
  await page.getByRole("spinbutton", { name: "更新间隔（天）" }).fill("5");
  await expect(run).toBeDisabled();
  await expect(page.locator("#settings-panel-catalog")).toContainText("先保存「海报墙更新间隔」的更改");
  await dock(page).getByRole("button", { name: "撤销更改" }).click();
  await expect(run).toBeEnabled();
  // 改了无关的字段（TMDB 凭据）不影响立即更新。
  await page.getByRole("button", { name: "元数据", exact: true }).click();
  await page.getByLabel("TMDB API Key / Read Access Token", { exact: true }).fill("unrelated");
  await page.getByRole("button", { name: "海报墙与收藏" }).click();
  await expect(run).toBeEnabled();
  // 改了代理（海报墙要经代理访问 Bangumi）就要先保存。
  await page.getByRole("button", { name: "网络代理" }).click();
  await page.getByRole("combobox", { name: "代理模式" }).selectOption("off");
  await page.getByRole("button", { name: "海报墙与收藏" }).click();
  await expect(run).toBeDisabled();
  await expect(page.locator("#settings-panel-catalog")).toContainText("先保存「代理模式」的更改");
  await dock(page).getByRole("button", { name: "撤销更改" }).click();
});

test("统一保存：海报墙间隔与设置一起提交，部分失败分别汇报并定位到出错项", async ({ page, request }) => {
  const original = (await (await request.get("/api/settings")).json()).rss_global_exclude;
  try {
    await page.goto("/#/settings?section=bangumi");
    await page.getByRole("spinbutton", { name: "更新间隔（天）" }).fill("4");
    await page.getByRole("button", { name: "新番追更" }).click();
    const exclude = page.getByLabel("全局排除正则");
    await exclude.fill("(");
    await expect(dock(page)).toContainText("2 项更改未保存");
    await expect(dock(page)).toContainText("海报墙与收藏、新番追更");
    await dock(page).getByRole("button", { name: "查看更改" }).click();
    await expect(page.locator("#settings-changes")).toContainText("海报墙更新间隔");
    await expect(page.locator("#settings-changes")).toContainText("全局排除正则");
    // 先离开出错项所在的分区，保存失败后应自动切回来并聚焦。
    await page.getByRole("button", { name: "账户管理" }).click();
    const order: string[] = [];
    page.on("request", (r) => {
      if (r.method() === "PUT") order.push(new URL(r.url()).pathname);
    });
    await dock(page).getByRole("button", { name: "保存设置" }).click();
    await expect(dock(page).getByRole("alert")).toContainText("已保存海报墙更新间隔");
    await expect(dock(page).getByRole("alert")).toContainText("主设置未保存：全局排除正则无效");
    expect(order).toEqual(["/api/settings", "/api/catalog-refresh"]);
    await expect(page).toHaveURL(/section=tracking&panel=filters/);
    await expect(exclude).toBeFocused();
    await expect(exclude).toHaveAttribute("aria-invalid", "true");
    // 成功的部分已经清出草稿，失败的留着。
    await expect(dock(page)).not.toContainText("2 项");
    await exclude.fill("720p|合集");
    await expect(dock(page)).toContainText("1 项更改未保存");
    await dock(page).getByRole("button", { name: "保存设置" }).click();
    await expect(page.getByText("设置已保存")).toBeVisible();
    await expect(dock(page)).toHaveCount(0);
    // 先换到不带 panel 的地址再刷新。停在出错的卡片上刷新，页面会自动滚过去，侧栏跟着移动，点分区可能点空。
    await page.goto("/#/settings?section=bangumi");
    await page.reload();
    await expect(page.getByRole("spinbutton", { name: "更新间隔（天）" })).toHaveValue("4");
  } finally {
    await request.put("/api/settings", { data: { rss_global_exclude: original } });
    await request.put("/api/catalog-refresh", { data: { days: 7 } });
  }
});

test("后端指明出错字段时切到对应分区并聚焦，路径映射按行定位", async ({ page }) => {
  let reply: Record<string, unknown> = {};
  await page.route("**/api/settings", (route) =>
    route.request().method() === "PUT"
      ? route.fulfill({ status: 422, json: reply })
      : route.fallback(),
  );
  await page.goto("/#/settings?section=library");
  const add = page.getByRole("button", { name: "添加目录映射" });
  await add.click();
  await add.click();
  await page.getByRole("button", { name: "元数据", exact: true }).click();
  await page.getByLabel("TMDB API Key / Read Access Token", { exact: true }).fill("two-fields-changed");
  await page.getByRole("button", { name: "网络代理" }).click();

  // detail 里带字段、行号和分区。
  reply = {
    detail: {
      message: "目录映射的本地路径不能为根目录",
      field: "path_mappings",
      index: 1,
      settings: { section: "library", panel: "mappings" },
    },
  };
  await dock(page).getByRole("button", { name: "保存设置" }).click();
  await expect(page).toHaveURL(/section=library&panel=mappings/);
  await expect(page.locator("#setting-path_mappings-1")).toBeFocused();
  await expect(page.locator("#setting-path_mappings-1")).toHaveAttribute("aria-invalid", "true");
  await expect(dock(page).getByRole("alert")).toHaveText("目录映射的本地路径不能为根目录");

  // 字段写在顶层也认；只有 fields 时取第一个。
  reply = { detail: "TMDB 凭据格式无效", fields: ["tmdb_token", "tvdb_key"] };
  await dock(page).getByRole("button", { name: "保存设置" }).click();
  await expect(page).toHaveURL(/section=metadata&panel=tmdb/);
  await expect(page.getByLabel("TMDB API Key / Read Access Token", { exact: true })).toBeFocused();

  // 没有字段信息时只显示原错误，不乱跳。
  reply = { detail: "保存失败，请稍后重试" };
  await page.getByRole("button", { name: "网络代理" }).click();
  await dock(page).getByRole("button", { name: "保存设置" }).click();
  await expect(dock(page).getByRole("alert")).toHaveText("保存失败，请稍后重试");
  await expect(page).toHaveURL(/section=proxy$/);
  await dock(page).getByRole("button", { name: "撤销更改" }).click();
});

test("保存中把默认元数据源改回原值，回包后仍可保存最后一次选择", async ({ page }) => {
  const { promise, resolve } = Promise.withResolvers<void>();
  const saved: string[] = [];
  await page.route("**/api/settings", async route => {
    const response = await route.fetch({ method: "GET" });
    const settings = await response.json();
    if (route.request().method() === "PUT") {
      saved.push(route.request().postDataJSON().default_provider);
      await promise;
    }
    await route.fulfill({ json: { ...settings, default_provider: saved.at(-1) || "tmdb" } });
  });
  await page.goto("/#/settings");
  const provider = page.locator("#setting-default_provider");
  const save = dock(page).getByRole("button", { name: "保存设置" });
  await provider.selectOption("tvdb");
  await save.click();
  await expect.poll(() => saved).toEqual(["tvdb"]);
  await provider.selectOption("tmdb");
  resolve();
  await expect(save).toBeEnabled();
  await expect(provider).toHaveValue("tmdb");
  await save.click();
  await expect(dock(page)).toHaveCount(0);
  expect(saved).toEqual(["tvdb", "tmdb"]);
});

test("有未保存的更改时离开设置页要确认", async ({ page }) => {
  await page.goto("/#/settings");
  const field = page.getByLabel("TMDB API Key / Read Access Token", { exact: true });
  await field.fill("unsaved");
  let asked = "";
  page.once("dialog", (dialog) => {
    asked = dialog.message();
    void dialog.dismiss();
  });
  await page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "首页" }).click();
  await expect.poll(() => asked).toContain("1 项更改没有保存");
  await expect(page).toHaveURL(/#\/settings/);
  await expect(field).toHaveValue("unsaved");
  // 设置页内换分区不问。
  await page.getByRole("button", { name: "下载与字幕" }).click();
  await expect(page).toHaveURL(/section=download/);
  page.once("dialog", (dialog) => void dialog.accept());
  await page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "首页" }).click();
  await expect(page).toHaveURL(/#\/wall/);
  await expect(page.getByRole("heading", { name: "新番海报墙" })).toBeVisible();
});

test("网络代理按组勾选服务，用一个按钮检测外部站点，并带上未保存的地址", async ({ page }) => {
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
  await expect(page.locator(".settings-section-head")).toContainText("一键检测 10 个外部站点");
  await page.getByRole("combobox", { name: "代理模式" }).selectOption("custom");
  await page.getByLabel("HTTP(S) 代理地址", { exact: true }).fill("http://lan-proxy:8080");
  await expect(page.getByRole("group", { name: "元数据" })).toBeVisible();
  await expect(page.getByRole("group", { name: "片源与订阅" })).toBeVisible();
  await expect(
    page.getByRole("checkbox", { name: "在线字幕（VCB、喵萌奶茶屋、OpenSubtitles）" }),
  ).toBeVisible();
  await expect(page.getByRole("checkbox", { name: "AniBT", exact: true })).toBeChecked();
  await expect(page.getByRole("checkbox", { name: "AnimeGarden", exact: true })).toBeChecked();
  await page.getByRole("checkbox", { name: "TMDB", exact: true }).check();
  await page.getByRole("checkbox", { name: "U2 分享园", exact: true }).check();
  // 旧的逐站测试按钮合并成一个。
  await expect(page.getByRole("button", { name: /^测试网络|^测试 Nyaa|^测试动漫花园/ })).toHaveCount(0);
  const captured = page.waitForRequest((req) => req.url().endsWith("/api/settings/test-sites"));
  await page.getByRole("button", { name: "检测外部站点" }).click();
  const draft = (await captured).postDataJSON().draft;
  expect(draft.proxy_url).toBe("http://lan-proxy:8080");
  expect(draft.proxy_services).toEqual([
    "bangumi",
    "nyaa",
    "dmhy",
    "mikan",
    "anibt",
    "animegarden",
    "github",
    "tmdb",
    "u2",
  ]);
  await expect(page.getByText("2 个正常 · 1 个异常")).toBeVisible();
  await expect(page.getByText("2 个正常 · 1 个异常")).toContainText("基于未保存更改");
  const rows = page.getByRole("list", { name: "站点检测结果" }).getByRole("listitem");
  await expect(rows).toHaveCount(3);
  // 异常站点排在最前，并写明原因。
  await expect(rows.first()).toContainText("Mikan（蜜柑计划）");
  await expect(rows.first()).toContainText("异常");
  await expect(rows.first()).toContainText("evil.example");
  await expect(rows.nth(1)).toContainText("代理 · 0.4 秒");
  await expect(page.getByRole("button", { name: "重新检测" })).toBeEnabled();
  await expect(
    page.getByRole("navigation", { name: "设置分类" }).getByRole("button", { name: "网络代理" }),
  ).toHaveAttribute("aria-description", "有异常，有未保存的更改");
  // 改代理会让检测结果失效。
  await page.getByRole("checkbox", { name: "AniBT", exact: true }).uncheck();
  await expect(rows).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("combobox", { name: "代理模式" })).toHaveValue("inherit");
  await expect(page.request.get("/licenses.html").then((r) => r.status())).resolves.toBe(200);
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
  await expect(page.locator("[data-panel]")).toHaveCount(5);
  expect(
    await page.locator("[data-panel]").evaluateAll((all) => all.map((el) => el.getAttribute("data-panel"))),
  ).toEqual(["connection", "scan", "index", "webhook", "sections"]);
  const rules = page.locator(".plex-sections");
  await expect(rules).toBeVisible();
  await expect(rules).toContainText("BD 番剧库");
  await expect(rules).toContainText("当季追番");

  // 改回原值后应不再提示未保存的更改（P2-18）
  await page.getByLabel("BD 番剧库 默认片源").selectOption("bd");
  await expect(dock(page)).toContainText("1 项更改未保存");
  await expect(dock(page)).toContainText("媒体服务器");
  await page.getByLabel("BD 番剧库 默认片源").selectOption("auto");
  await expect(dock(page)).toHaveCount(0);

  await page.getByLabel("BD 番剧库 默认片源").selectOption("bd");
  await page.getByLabel("当季追番 默认片源").selectOption("web");
  await page.getByRole("button", { name: "保存设置" }).click();
  await expect(page.getByText("设置已保存")).toBeVisible();
  expect(savedPatch?.plex_section_tiers).toEqual({ "1": "bd", "2": "web" });

  // 修改 Plex 服务器地址草稿时应冻结旧媒体库下拉框，防止把旧库规则带入新服务器（P2-17）
  await page.getByLabel("Plex 服务器地址").fill("http://192.168.1.99:32400");
  await expect(page.getByLabel("BD 番剧库 默认片源")).toBeDisabled();
  await expect(rules).toContainText("检测到 Plex 服务器地址变更");
  // 改地址会让「同步 Plex 媒体库」先等保存。
  await expect(page.getByRole("button", { name: "同步 Plex 媒体库" })).toBeDisabled();
  await expect(page.locator("#settings-panel-index")).toContainText("先保存「Plex 服务器地址」的更改");
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("Plex 侧追番目录：没填 Plex 地址时灰显，与剧集库重合时提醒会被判为 WEB", async ({ page }) => {
  await page.route("**/api/plex/status", (route) =>
    route.fulfill({
      json: {
        state: "ready",
        syncing: false,
        updated: 1790000000,
        counts: { sections: 1, works: 1, episodes: 1 },
        sections: [{ key: "1", title: "Anime", type: "show", locations: ["/media/anime"] }],
        message: "",
      },
    }),
  );
  await page.goto("/#/settings?section=plex&panel=scan");
  const scan = page.locator("#settings-panel-scan");
  await expect(scan).toBeInViewport();
  await expect(scan).toContainText("未单独设置，与剧集库目录相同");
  const remote = page.getByLabel("Plex 侧追番目录（可选）");
  await expect(remote).toBeDisabled();
  await page.getByLabel("Plex 服务器地址").fill("http://plex:32400");
  await expect(remote).toBeEnabled();
  await remote.fill("/media/anime/tracking");
  const warning = scan.locator(".settings-path-warning");
  await expect(warning).toContainText("这个路径也会被当作追番目录，其中的文件在自动识别时会被判为 WEB");
  await expect(warning).not.toHaveClass(/is-error/);
  // 覆盖了 Plex 剧集库的根目录：升级为错误样式，仍可编辑和清空。
  await remote.fill("/media");
  await expect(warning).toHaveClass(/is-error/);
  await warning.getByRole("button", { name: "清空" }).click();
  await expect(remote).toHaveValue("");
  await expect(warning).toHaveCount(0);
  // 换 Plex 地址时提醒会一并清空的项：演示数据没有已保存的 Plex，所以没有提醒。
  await expect(page.locator("#settings-panel-connection .notice-warn")).toHaveCount(0);
  await dock(page).getByRole("button", { name: "撤销更改" }).click();
});

test("窄屏用顶部的分区选择器和分组抽屉切换分区", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/settings");
  await expect(page.getByRole("navigation", { name: "设置分类" })).toBeHidden();
  const picker = page.getByRole("button", { name: "切换设置分区，当前：元数据" });
  await expect(picker).toBeVisible();
  await page.getByLabel("TMDB API Key / Read Access Token", { exact: true }).fill("mobile-draft");
  await picker.click();
  const drawer = page.getByRole("dialog", { name: "设置分区" });
  await expect(drawer).toBeVisible();
  await expect(drawer.getByRole("heading")).toHaveText(["基础配置", "媒体同步", "获取规则", "系统"]);
  await expect(drawer.getByRole("button", { name: "元数据", exact: true })).toHaveAttribute(
    "aria-description",
    "有未保存的更改",
  );
  await drawer.getByRole("button", { name: "网络代理" }).click();
  await expect(drawer).toBeHidden();
  await expect(page).toHaveURL(/section=proxy/);
  await expect(page.getByRole("button", { name: "切换设置分区，当前：网络代理" })).toBeVisible();
  // 选择器吸附在顶部：滚到页面下方仍然可见。
  await page.mouse.wheel(0, 1200);
  await expect(page.getByRole("button", { name: "切换设置分区，当前：网络代理" })).toBeInViewport();
  await expect(dock(page)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(391);
});

test("整理命名：剧集与电影文件夹格式可选，文件名模板实时预览、校验并保存", async ({ page }) => {
  await page.goto("/#/settings?section=library&panel=naming");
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
  await expect(page.getByRole("alert").filter({ hasText: "季集编号" })).toBeVisible();
  await template.fill("{{title}} - ");
  await page
    .getByRole("list", { name: "剧集可用变量" })
    .getByRole("button", { name: "{{season_episode}}", exact: true })
    .click();
  await expect(template).toHaveValue("{{title}} - {{season_episode}}");
  await expect(tvPreview).toContainText("星轨档案 (2023) {tmdb-900001}/S01/星轨档案 - S01E03.mkv");
  // 收起后仍能看到按草稿生成的路径。
  await page.getByRole("button", { name: "收起剧集命名" }).click();
  await expect(page.locator(".naming-peek").first()).toContainText(
    "星轨档案 (2023) {tmdb-900001}/S01/星轨档案 - S01E03.mkv",
  );
  await page.getByRole("button", { name: "展开剧集命名" }).click();

  await movieFolder.selectOption("title_year_id");
  await expect(moviePreview).toContainText("星轨档案 剧场版 (2025) {tmdb-900002}/星轨档案 剧场版.mkv");
  await movieTemplate.fill("movie");
  await expect(page.getByRole("alert").filter({ hasText: "相同的文件名" })).toBeVisible();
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
  await expect(folder).toHaveValue("title_year_id");
  await expect(template).toHaveValue("{{title}} - {{season_episode}}");
  await expect(movieFolder).toHaveValue("title_year_id");
  await expect(movieTemplate).toHaveValue("{{title}}{% if year %} ({{year}}){% endif %}");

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

test("账户管理：按档位创建访问令牌，明文只显示一次，撤销前确认", async ({ page }) => {
  type Item = { id: string; name: string; scope: string; hint: string; created: number; expires: number | null; last_used: null };
  let items: Item[] = [];
  await page.route("**/api/auth/session", (route) => route.fulfill({ json: { required: true, authenticated: true } }));
  await page.route("**/api/auth/tokens", async (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { items } });
    const body = route.request().postDataJSON();
    expect(body).toEqual({ name: "家里的 Claude", scope: "operate", expires_days: null });
    const item = { id: "t1", name: body.name, scope: body.scope, hint: "wxyz", created: 1, expires: null, last_used: null };
    items = [item];
    await route.fulfill({ json: { token: "hoshi_fictional-wxyz", item } });
  });
  await page.route("**/api/auth/tokens/t1", (route) => {
    expect(route.request().method()).toBe("DELETE");
    items = [];
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/#/settings?section=account&panel=tokens");
  const card = page.locator("#settings-panel-tokens");
  await expect(card.getByRole("radio", { name: "只读" })).toBeChecked();
  await card.getByLabel("令牌名称").fill("家里的 Claude");
  await card.getByRole("radio", { name: "可操作" }).check();
  // 选中的单选项不套文本框的聚焦光圈。
  await expect(card.getByRole("radio", { name: "可操作" })).toHaveCSS("box-shadow", "none");
  await card.getByLabel("有效期").selectOption({ label: "不过期" });
  await card.getByRole("button", { name: "创建令牌" }).click();
  await expect(card.getByLabel("令牌", { exact: true })).toHaveValue("hoshi_fictional-wxyz");
  await card.getByRole("button", { name: "我已保存" }).click();
  await expect(card.getByLabel("令牌", { exact: true })).toHaveCount(0);
  const row = card.getByRole("list", { name: "已有的访问令牌" }).getByRole("listitem");
  await expect(row).toContainText("家里的 Claude");
  await expect(row).toContainText("尾号 wxyz · 不过期 · 还没用过");
  await row.getByRole("button", { name: "撤销 家里的 Claude" }).click();
  await row.getByRole("button", { name: "确认撤销" }).click();
  await expect(row).toHaveCount(0);
});
