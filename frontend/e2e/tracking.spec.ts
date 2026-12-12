import { expect, test, libraryAsList } from "./fixtures";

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
