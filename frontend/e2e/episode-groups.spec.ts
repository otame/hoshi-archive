import { expect, test, type Page } from "./fixtures";

// 星轨档案（TMDB 900001）在演示数据里有两个剧集组：「分段放送」把第一季拆成两季，
// 「连续编排」把两季排成一季。剧集组在作品页「更多」菜单的集序里切换。
async function chooseOrder(page: Page, name: RegExp) {
  await page.getByLabel("更多操作").click();
  await page.getByRole("button", { name }).click();
}

test("从海报条目进来换成剧集组，按核实范围或首播日选好季", async ({ page }) => {
  const picker = page.getByLabel("下载季", { exact: true });
  await page.goto("/#/work/tmdb/tv/900001?subject=3301");
  await expect(picker).toHaveValue("1");

  await page.getByLabel("更多操作").click();
  await expect(page.locator(".banner-menu-label", { hasText: "TMDB 剧集组" })).toBeVisible();
  await expect(page.getByRole("button", { name: "将所选整季记为本番对应范围" })).toBeVisible();
  await page.getByRole("button", { name: /^分段放送/ }).click();
  await expect(picker).toHaveValue("1");
  await expect(picker.locator("option:checked")).toHaveText("第 1 季（第一部分） · 6 集");
  await expect(page.getByText("按首播日期匹配")).toBeVisible();
  await expect(page.getByText("整季 6 集", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "搜索片源", exact: true })).toBeEnabled();

  // Plex 那边入库后自动改成同一个剧集组；剧集组下照样能记本番对应范围（按播出集序记）。
  await page.getByLabel("更多操作").click();
  await expect(page.getByText(/集序改成 TMDB 剧集组「分段放送」/)).toBeVisible();
  await expect(page.getByRole("button", { name: /^分段放送/ })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: /^将所选整季记为本番对应范围/ })).toBeEnabled();
  await page.keyboard.press("Escape");

  // 已核实的分割放送（播出集序 S01E07–E12）正好是剧集组的第 2 季。
  await page.goto("/#/work/tmdb/tv/900001?subject=3304");
  await expect(picker).toHaveValue("mapped");
  await chooseOrder(page, /^分段放送/);
  await expect(picker).toHaveValue("2");
  await expect(page.getByText("已核实播出范围")).toBeVisible();
});

test("自己选过的季，换集序后按同样的集找到对应的季", async ({ page }) => {
  const picker = page.getByLabel("下载季", { exact: true });
  await page.goto("/#/work/tmdb/tv/900001");
  await expect(picker).toHaveValue("1");
  await picker.selectOption("2");
  await chooseOrder(page, /^分段放送/);
  // 播出集序的第 2 季在这个剧集组里是第 3 季「续篇」。
  await expect(picker).toHaveValue("3");
  await expect(page.getByText("按切换前所选的集对应")).toBeVisible();

  await picker.selectOption("2");
  await chooseOrder(page, /^连续编排/);
  await expect(picker).toHaveValue("1");
  await expect(page.getByText("整季 14 集", { exact: true })).toBeVisible();

  // 回到播出集序：连续编排这一季的 14 集，大部分在播出集序的第 1 季。
  await chooseOrder(page, /^播出集序/);
  await expect(picker).toHaveValue("1");
  await expect(page.getByText("整季 12 集", { exact: true })).toBeVisible();
});

test("建过剧集组片单后，从海报条目进来默认用这个剧集组，本番对应范围按播出集序记", async ({
  page,
  request,
}) => {
  const picker = page.getByLabel("下载季", { exact: true });
  const aired = ["S01E07", "S01E08", "S01E09", "S01E10", "S01E11", "S01E12"];
  const made = await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      order: "group:6400000000000000000a0001",
      keys: ["S02E01", "S02E02", "S02E03", "S02E04", "S02E05", "S02E06"],
    },
  });
  expect(made.ok()).toBe(true);

  // 链接没写集序：按这部作品惯用的剧集组打开，海报条目按播出集序记的范围换成剧集组的第 2 季。
  await page.goto("/#/work/tmdb/tv/900001?subject=3301&keys=" + aired.join(","));
  await expect(picker).toHaveValue("2");
  await expect(page.getByText("已匹配海报条目")).toBeVisible();
  await page.getByLabel("更多操作").click();
  await expect(page.getByRole("button", { name: /^分段放送/ })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: /^将所选整季记为本番对应范围/ }).click();
  await expect(page.getByText("已把所选整季记为这部动画的本番对应范围")).toBeVisible();
  const matches = await (
    await request.get("/api/discovery/3301/matches?provider=tmdb&order=aired")
  ).json();
  const locked = matches.items.find((m: { status: string }) => m.status === "locked");
  expect(locked.keys).toEqual(aired);

  // 链接写明了播出集序就照办。
  await page.goto("/#/work/tmdb/tv/900001?order=aired");
  await page.getByLabel("更多操作").click();
  await expect(page.getByRole("button", { name: /^播出集序/ })).toHaveAttribute("aria-pressed", "true");
});
