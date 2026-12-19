import { expect, test } from "./fixtures";

// 虚构条目「潮汐电台」的播出日期固定在 2026 年 10–11 月。
test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-10-18T12:00:00+08:00"));
});

test("一页选完主字幕组和备用字幕组：一起试匹配，保存后修改订阅还能接着调整", async ({
  page,
  request,
}) => {
  await page.goto("/#/work/tmdb/tv/900022");
  await page.getByRole("button", { name: "搜索蜜柑" }).click();
  const list = page.getByRole("group", { name: "选择字幕组" });
  await expect(list.getByRole("button")).toHaveCount(3);

  // 点卡片选主字幕组，勾「备用」选备用字幕组；主字幕组那张卡没有备用开关。
  const loli = list.getByRole("button", { name: /^LoliHouse/ });
  await loli.click();
  await expect(loli).toHaveAttribute("aria-pressed", "true");
  await list.getByRole("checkbox", { name: "喵萌奶茶屋 设为备用字幕组" }).check();
  await list.getByRole("checkbox", { name: "ANi 设为备用字幕组" }).check();
  await expect(list.getByRole("checkbox")).toHaveCount(2);
  await expect(list.getByRole("checkbox", { checked: true })).toHaveCount(2);
  // 刚勾上的那组列出最近发布，标着是备用字幕组。
  await expect(page.getByRole("region", { name: "ANi 最近发布" })).toContainText("备用字幕组");
  const chosen = page.locator(".subscribe-chosen");
  await expect(chosen).toContainText("LoliHouse");
  await expect(chosen).toContainText("喵萌奶茶屋、ANi");

  // 备用的设成主字幕组：不再算备用，原来的主字幕组也不会自动变成备用。
  await list.getByRole("button", { name: /^ANi/ }).click();
  await expect(list.getByRole("checkbox", { name: "ANi 设为备用字幕组" })).toHaveCount(0);
  await expect(list.getByRole("checkbox", { name: "LoliHouse 设为备用字幕组" })).not.toBeChecked();
  await loli.click();
  await list.getByRole("checkbox", { name: "ANi 设为备用字幕组" }).check();

  // 主字幕组和备用字幕组一起试拉：同一集只下主字幕组的。
  await page.getByRole("button", { name: "试匹配预览" }).click();
  const preview = page.getByRole("region", { name: "试匹配预览结果" });
  await expect(preview.getByText(/命中 2/)).toBeVisible();
  await expect(preview.getByText("备用 · 喵萌奶茶屋").first()).toBeVisible();
  await expect(preview.getByText("备用不需要").first()).toBeVisible();

  await page.getByRole("button", { name: "开启追番订阅" }).click();
  await expect(page).toHaveURL(/#\/collections\/[a-f0-9]+$/);
  const cid = page.url().split("/").pop()!;
  const saved = await (await request.get("/api/collections/" + cid + "/subscription")).json();
  expect(
    saved.subscription.feeds.map((f: { subgroup_name: string; backup?: boolean }) => [
      f.subgroup_name,
      Boolean(f.backup),
    ]),
  ).toEqual([
    ["LoliHouse", false],
    ["喵萌奶茶屋", true],
    ["ANi", true],
  ]);

  // 修改订阅：先列出已选的组，点「调整字幕组」直接读这部番的名单，已选的都标着。
  await page.getByRole("button", { name: "追更规则", exact: true }).click();
  const current = page.locator(".subscribe-current-groups");
  await expect(current).toContainText("LoliHouse");
  await expect(current).toContainText("喵萌奶茶屋、ANi");
  await page.getByRole("button", { name: "自定义 RSS" }).click();
  await expect(page.getByLabel("自定义 HTTPS RSS 地址")).toHaveValue("");
  await expect(page.getByRole("button", { name: "保存追更规则" })).toBeDisabled();
  await page.getByRole("button", { name: "Mikan 蜜柑" }).click();
  await current.getByRole("button", { name: "调整字幕组" }).click();
  await expect(list.getByRole("button", { name: /^LoliHouse/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(list.getByRole("checkbox", { name: "喵萌奶茶屋 设为备用字幕组" })).toBeChecked();
  await list.getByRole("checkbox", { name: "ANi 设为备用字幕组" }).uncheck();
  // 换主字幕组时说明：保存后之前从其他字幕组下的集会换成新主字幕组的。
  const switchNote = page.getByText(/^换了主字幕组：保存后/);
  await list.getByRole("button", { name: /^ANi/ }).click();
  await expect(switchNote).toContainText("会在 ANi 发布同一集时换成它的版本");
  await list.getByRole("button", { name: /^LoliHouse/ }).click();
  await expect(switchNote).toHaveCount(0);
  await page.getByRole("button", { name: "保存追更规则" }).click();
  await expect
    .poll(async () => {
      const data = await (await request.get("/api/collections/" + cid + "/subscription")).json();
      return data.subscription.feeds.map((f: { subgroup_name: string }) => f.subgroup_name);
    })
    .toEqual(["LoliHouse", "喵萌奶茶屋"]);

  // 订阅页的卡片写着主字幕组，配了备用字幕组的多一个「备用」标签。
  await page.goto("/#/tracking");
  const card = page.locator('a[href="#/collections/' + cid + '?tab=tracking"]').first();
  await expect(card.locator(".tracking-group").first()).toHaveText("LoliHouse");
  await expect(card.locator(".tracking-group.is-backup")).toHaveText("备用 · 喵萌奶茶屋");

  // 换源保存后，再切回蜜柑不能显示上一份订阅的主字幕组或沿用自定义地址。
  await card.click();
  await page.getByRole("button", { name: "自定义 RSS" }).click();
  await page.getByLabel("自定义 HTTPS RSS 地址").fill("https://example.com/feed.xml");
  const refreshed = page.waitForResponse((response) =>
    response.url().endsWith("/api/collections/" + cid + "/subscription") &&
    response.request().method() === "GET",
  );
  await page.getByRole("button", { name: "保存追更规则" }).click();
  const updated = await (await refreshed).json();
  expect(updated.subscription.feeds[0].type).toBe("custom_rss");
  await expect(page.getByText(/备用字幕组只配合蜜柑订阅源使用/)).toHaveCount(0);
  await page.getByRole("button", { name: "Mikan 蜜柑" }).click();
  await expect(current).toHaveCount(0);
  await expect(page.getByRole("button", { name: "保存追更规则" })).toBeDisabled();
});
