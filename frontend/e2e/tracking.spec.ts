import { expect, test } from "@playwright/test";

test("新番追更全链路：实时预览订阅、追番仪表盘、Demo 推送入库与完结停订", async ({
  page,
  request,
}) => {
  await page.goto("/#/work/tmdb/tv/900022");
  await expect(page.getByRole("heading", { name: "潮汐电台" })).toBeVisible();

  // 当季在播作品默认处于「订阅新番追更（RSS）」模式
  const modeGroup = page.getByRole("group", { name: "获取方式" });
  await expect(
    modeGroup.getByRole("button", { name: "订阅新番追更（RSS）" }),
  ).toHaveAttribute("aria-pressed", "true");

  // 搜索离线 Mikan 字幕组并点击实时回放预览
  await page.getByRole("button", { name: "搜索蜜柑" }).click();
  await expect(
    page.getByRole("button", { name: /喵萌奶茶屋/ }),
  ).toBeVisible();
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

    // 打开「追番」仪表盘确认本周追更卡片与最近到货指向同一季档案
    await page
      .getByRole("navigation", { name: "主导航" })
      .getByRole("link", { name: "追番" })
      .click();
    await expect(page.getByRole("heading", { name: "追番" })).toBeVisible();
    await expect(
      page.locator('a[href="#/collections/' + cid + '"]').first(),
    ).toBeVisible();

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

    const clockRes = await (
      await request.post("/api/demo/tracking/advance", {
        data: { collection_id: cid, action: "advance_clock", days: 8 },
      })
    ).json();
    expect(clockRes.completion?.completed).toBe(true);

    // 确认片单列表的「等待蓝光」分组中可见该完结番剧
    await page
      .getByRole("navigation", { name: "主导航" })
      .getByRole("link", { name: "片单" })
      .click();
    await page
      .getByRole("group", { name: "按状态筛选" })
      .getByRole("button", { name: /^等待蓝光/ })
      .click();
    await expect(
      page.locator('a[href="#/collections/' + cid + '"]'),
    ).toBeVisible();
  } finally {
    await request.post("/api/demo/tracking/advance", {
      data: { action: "reset_clock" },
    });
    await request.delete("/api/collections/" + cid);
  }
});
