import { expect, test, libraryAsList } from "./fixtures";

// 虚构条目「潮汐电台」的播出日期固定在 2026 年 10–11 月。
test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-10-18T12:00:00+08:00"));
});

// 放在全链路之前：这条只看不存，不影响后面那条开订阅。
test("蜜柑字幕组分两步读：名单先出来，选中哪组才读哪组的发布，读失败可以重试", async ({
  page,
}) => {
  await libraryAsList(page);
  const asked: string[] = [];
  let letFirstThrough = () => {};
  const firstHeld = new Promise<void>((resolve) => (letFirstThrough = resolve));
  let loliFails = true;
  await page.route(/\/api\/tracking\/mikan\/\d+\/subgroups\/\d+$/, async (route) => {
    const sid = route.request().url().split("/").pop()!;
    asked.push(sid);
    if (sid === "382") await firstHeld;
    if (sid === "370" && loliFails) {
      loliFails = false;
      return route.fulfill({
        status: 503,
        json: { detail: "连接或读取来源超时", code: "UPSTREAM_TIMEOUT" },
      });
    }
    return route.continue();
  });
  await page.goto("/#/work/tmdb/tv/900022");
  await page.getByRole("button", { name: "搜索蜜柑" }).click();

  // 名单不等任何一组的发布记录：三个字幕组带着最后更新日期先列出来，默认选中最近更新的那组。
  const list = page.getByRole("group", { name: "选择字幕组" });
  await expect(list.getByRole("button")).toHaveCount(3);
  const miao = list.getByRole("button", { name: /^喵萌奶茶屋/ });
  await expect(miao).toHaveAttribute("aria-pressed", "true");
  await expect(miao).toContainText("10-16");
  const miaoReleases = page.getByRole("region", { name: "喵萌奶茶屋 最近发布" });
  await expect(miaoReleases).toContainText("正在读取蜜柑上的最近发布");
  // 读发布记录时不占用搜索和订阅按钮。
  await expect(page.getByRole("button", { name: "搜索蜜柑" })).toBeEnabled();
  letFirstThrough();
  await expect(miaoReleases).toContainText("更新至第 2 集");
  await expect(miao).toContainText("更新至第 2 集");

  // 另一组读失败：显示原因和重试，重试后读到。
  await list.getByRole("button", { name: /^LoliHouse/ }).click();
  const loli = page.getByRole("region", { name: "LoliHouse 最近发布" });
  await expect(loli.getByRole("alert")).toContainText("连接或读取来源超时");
  await loli.getByRole("button", { name: "重试" }).click();
  await expect(loli).toContainText("[LoliHouse][潮汐电台]");

  // 点回读过的那组直接显示，不再请求；没点过的 ANi 一次也没读。
  await miao.click();
  await expect(miaoReleases).toContainText("更新至第 2 集");
  expect(asked).toEqual(["382", "370", "370"]);
});

test("新番追更全链路：实时预览订阅、追番仪表盘、Demo 推送入库与完结停订", async ({
  page,
  request,
}) => {
  await libraryAsList(page);
  await page.goto("/#/work/tmdb/tv/900022");
  await expect(page.getByRole("heading", { name: "潮汐电台" })).toBeVisible();

  // 当季在播作品默认选中「订阅追更」，并标着推荐
  const modeGroup = page.getByRole("group", { name: "获取方式" });
  const follow = modeGroup.getByRole("button", { name: /^订阅追更/ });
  await expect(follow).toHaveAttribute("aria-pressed", "true");
  await expect(follow).toContainText("推荐");

  // 搜索离线 Mikan 字幕组并点击实时回放预览
  await page.getByRole("button", { name: "搜索蜜柑" }).click();
  await expect(
    page.getByRole("button", { name: /喵萌奶茶屋/ }),
  ).toBeVisible();
  // 选中字幕组后列出它在蜜柑上的最近发布与更新进度
  await expect(
    page.getByRole("button", { name: /喵萌奶茶屋/ }),
  ).toContainText("更新至第 2 集");
  const releases = page.getByRole("region", { name: "喵萌奶茶屋 最近发布" });
  await expect(releases).toContainText("更新至第 2 集");
  await expect(
    releases.getByRole("list", { name: "发布记录" }).getByRole("listitem").first(),
  ).toContainText("[喵萌奶茶屋]");
  await page.getByRole("button", { name: /^LoliHouse/ }).click();
  await expect(page.getByRole("region", { name: "LoliHouse 最近发布" })).toBeVisible();
  await expect(releases).toHaveCount(0);
  await page.getByRole("button", { name: /^喵萌奶茶屋/ }).click();
  await page.getByRole("button", { name: "试匹配预览" }).click();
  const preview = page.getByRole("region", { name: "试匹配预览结果" });
  await expect(preview).toBeVisible();
  await expect(preview.getByText(/命中 2/)).toBeVisible();
  await expect(preview.getByText("跳过小数/总集篇")).toBeVisible();

  // 开启订阅并跳转到唯一季档案详情页
  await page.getByRole("button", { name: "开启追番订阅" }).click();
  await expect(page).toHaveURL(/#\/collections\/[a-f0-9]+$/);
  const cid = page.url().split("/").pop()!;

  try {
    // 切换至「追更规则」Tab 并立即拉取
    await page.getByRole("button", { name: "追更规则", exact: true }).click();
    await page.getByRole("button", { name: "立即拉取", exact: true }).click();
    await expect(
      page.getByRole("region", { name: "RSS 命中与跳过审计" }),
    ).toBeVisible();

    // 等待演示 E01/E02 单集自动入库（默认内嵌简中免外挂字幕）
    await expect
      .poll(
        async () => {
          const data = await (await request.get("/api/collections/" + cid)).json();
          return data.progress.published;
        },
        { timeout: 30000 },
      )
      .toBeGreaterThanOrEqual(2);

    // 打开「订阅」确认本周追更的卡片指向同一季档案，并说明已有几集就绪
    await page
      .getByRole("navigation", { name: "主导航" })
      .getByRole("link", { name: "订阅" })
      .click();
    await expect(
      page.getByRole("heading", { name: "订阅", exact: true, level: 1 }),
    ).toBeVisible();
    const week = page.getByRole("region", { name: "本周追更" });
    const following = week.locator('a[href="#/collections/' + cid + '"]');
    await expect(following).toBeVisible();
    await expect(following).toContainText(/已就绪 [2-9] \/ \d+ 集/);
    await expect(following).toContainText(/追更中 \d+ 集/);
    await expect(page.getByRole("region", { name: "最近订阅" })).toContainText("已就绪");

    // 设置里改成点订阅海报直接打开追更规则：点进去就是这部番的追更规则页。
    expect((await request.put("/api/settings", { data: { tracking_open: "rules" } })).ok()).toBe(true);
    await page.reload();
    const toRules = week.locator('a[href="#/collections/' + cid + '?tab=tracking"]');
    await expect(toRules).toBeVisible();
    await toRules.click();
    await expect(page.getByRole("button", { name: "追更规则", pressed: true })).toBeVisible();
    await expect(page.getByRole("region", { name: "新番 RSS 追更规则" })).toBeVisible();
    expect((await request.put("/api/settings", { data: { tracking_open: "collection" } })).ok()).toBe(true);

    await page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "片库" }).click();
    const shelved = page.locator(".download-card").filter({
      has: page.locator('a[href="#/collections/' + cid + '"]'),
    });
    await expect(shelved).toContainText(/追更中 \d+ 集/);

    // Demo 推送 FIN 末集并推进时钟 8 天触发自动完结停订
    expect(
      (
        await request.post("/api/demo/tracking/advance", {
          data: { collection_id: cid, action: "fin", episode: 6, poll: true },
        })
      ).ok(),
    ).toBeTruthy();

    await expect
      .poll(
        async () => {
          const data = await (await request.get("/api/collections/" + cid)).json();
          return data.progress.published;
        },
        { timeout: 30000 },
      )
      .toBe(6);
    await expect(shelved).toContainText("追更中 6/6");

    const clockRes = await (
      await request.post("/api/demo/tracking/advance", {
        data: { collection_id: cid, action: "advance_clock", days: 8 },
      })
    ).json();
    expect(clockRes.completion?.completed).toBe(true);

    // 完结后，片库原卡片自动更新，追更周历移除这部作品。
    await expect
      .poll(
        async () => {
          const data = await (await request.get("/api/collections/" + cid)).json();
          return data.readiness.done;
        },
        { timeout: 30000 },
      )
      .toBe(true);
    await expect(shelved).toBeVisible();
    await expect(shelved).toContainText("已完结");
    await page.goto("/#/tracking");
    await expect(page.getByRole("heading", { name: "订阅", level: 1 })).toBeVisible();
    await expect(page.locator('a[href="#/collections/' + cid + '"]')).toHaveCount(0);
  } finally {
    await request.post("/api/demo/tracking/advance", {
      data: { action: "reset_clock" },
    });
    await request.delete("/api/collections/" + cid);
  }
});
