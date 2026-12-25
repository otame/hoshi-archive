import { test, expect, libraryAsList } from "./fixtures";
import { order, readiness } from "./libraryFixtures";

test("同一行海报、标题区和评分对齐，切回年份复用已读页面", async ({ page }) => {
  const requests: string[] = [];
  await page.route("**/api/discovery?**", async (route) => {
    requests.push(route.request().url());
    const response = await route.fetch();
    const data = await response.json();
    if (data.items.length > 2)
      data.items[1].title =
        "特别长的动画标题测试，跨多行仍须保持同一行封面、日期和评分完全对齐";
    await route.fulfill({ response, json: data });
  });
  await page.goto("/#/wall");
  // 桌面版筛选平时收起，海报占满整行；点「筛选条件」后从右上角弹出。
  const filters = page.locator("#wall-filters");
  await expect(filters).toBeHidden();
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(filters).toBeVisible();
  await expect(page.getByLabel("地区", { exact: true })).toHaveValue("JP");
  await page.getByLabel("年份", { exact: true }).selectOption("2026");
  await page.getByRole("button", { name: "秋季", exact: true }).click();
  await expect(page.getByLabel("TV", { exact: true })).toBeChecked();
  await expect(page.getByLabel("WEB", { exact: true })).not.toBeChecked();
  await expect(page.locator(".poster")).toHaveCount(4);
  const geometry = await page.evaluate(() => {
    const cards = [...document.querySelectorAll(".poster")];
    const panel = document.querySelector("#wall-filters")!.getBoundingClientRect();
    return {
      filtersRight: panel.right,
      catalogRight: document.querySelector(".wall-catalog")!.getBoundingClientRect()
        .right,
      rows: cards
        .slice(0, 2)
        .map((c) =>
          [".posterart", "h3", ".meta", ".rating"].map(
            (s) => c.querySelector(s)!.getBoundingClientRect().top,
          ),
        ),
    };
  });
  // 弹出的筛选面板贴着内容区右边缘，不再占用一栏。
  expect(Math.abs(geometry.filtersRight - geometry.catalogRight)).toBeLessThanOrEqual(1);
  // Chrome lays out in 1/64 px steps, so aligned rows may differ by one step.
  geometry.rows[0].forEach((top, i) =>
    expect(Math.abs(top - geometry.rows[1][i])).toBeLessThanOrEqual(1 / 64),
  );
  await page.getByLabel("WEB", { exact: true }).check();
  await page.getByLabel("地区", { exact: true }).selectOption("CN");
  await expect(page.locator(".poster h3")).toHaveText(["南海风帆"]);
  // 只数切回去的那一页（2026 年秋季、地区 CN）自己的请求：一季读完约 400ms 后海报墙会顺手预读
  // 同一年的邻季（见文件末尾的用例），比如停在 2025 秋季时读 2025 夏季，这类请求随时可能插进来。
  const autumnReads = () =>
    requests.filter((url) => {
      const q = new URL(url).searchParams;
      return q.get("year") === "2026" && q.get("months") === "10,11,12" && q.get("region") === "CN";
    }).length;
  await page.getByLabel("年份", { exact: true }).selectOption("2025");
  await expect(page.getByText("当前筛选范围内没有作品。")).toBeVisible();
  const previous = autumnReads();
  expect(previous).toBeGreaterThan(0);
  await page.getByLabel("年份", { exact: true }).selectOption("2026");
  await expect(page.locator(".poster h3")).toHaveText(["南海风帆"]);
  expect(autumnReads()).toBe(previous);
  await expect(
    page.getByRole("button", { name: "秋季", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
});

test("窄屏可展开地区筛选", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/wall");
  await expect(page.getByRole("heading", { name: "新番海报墙" })).toBeVisible();
  await expect(page.getByLabel("地区", { exact: true })).toBeHidden();
  await page.getByRole("button", { name: "筛选条件" }).click();
  await expect(page.getByLabel("地区", { exact: true })).toHaveValue("JP");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBeTruthy();
});

test("目录海报可独立收藏，筛选和标记刷新后保留，取消后移出结果", async ({ page }) => {
  await page.addInitScript(() => {
    if (!sessionStorage.getItem("wall-v3-filter"))
      sessionStorage.setItem("wall-v3-filter", JSON.stringify({ year: 2026, months: "10,11,12" }));
  });
  await page.goto("/#/wall");
  const wall = page.locator(".wall-posters");
  const titles = wall.locator(".poster h3");
  const poster = wall.locator(".poster", { hasText: "星路观察局" });
  const filterToggle = page.getByRole("button", { name: /^筛选条件/ });
  const add = wall.getByRole("button", { name: "收藏《星路观察局》", exact: true });
  const remove = wall.getByRole("button", { name: "取消收藏《星路观察局》" });
  await expect(titles).toHaveCount(4);
  await expect(add).toHaveAttribute("aria-pressed", "false");
  // 先等海报位置稳定再悬停，避免入场动画期间的悬停重试把书签滚到固定顶栏下。
  await poster.scrollIntoViewIfNeeded();
  await expect(add).toHaveCSS("opacity", "0");
  await poster.hover();
  await expect(add).toHaveCSS("opacity", "1");
  await page.mouse.move(0, 0);
  await expect(add).toHaveCSS("opacity", "0");
  await poster.hover();
  await expect(add).toHaveCSS("opacity", "1");
  await add.click();
  await expect(remove).toHaveAttribute("aria-pressed", "true");
  await expect(page).toHaveURL(/#\/wall$/);
  await page.mouse.move(0, 0);
  await filterToggle.focus();
  await expect(remove).toHaveCSS("opacity", "1");

  await filterToggle.click();
  const filter = page.getByLabel("本地收藏", { exact: true });
  await expect(filter).toHaveValue("all");
  await filter.selectOption("no");
  await expect(titles).toHaveText(["零号天文台", "群青列车", "轨道来信"]);
  await filter.selectOption("yes");
  await expect(titles).toHaveText(["星路观察局"]);
  await page.reload();
  await expect(titles).toHaveText(["星路观察局"]);
  await poster.scrollIntoViewIfNeeded();
  await remove.click();
  await expect(wall.locator(".poster")).toHaveCount(0);
  await expect(page.getByText("当前筛选范围内没有作品。")).toBeVisible();
  await page.getByRole("button", { name: "移除筛选 本地已收藏" }).click();
  await expect(titles).toHaveCount(4);
  await expect(add).toHaveAttribute("aria-pressed", "false");
  await poster.focus();
  await page.keyboard.press("Tab");
  await expect(add).toBeFocused();
  await expect(add).toHaveCSS("opacity", "1");
});

test.describe("触屏海报墙", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

  test("窄屏在播海报左上角的本地收藏不遮挡 Bangumi，写入失败后仍可操作", async ({ page }) => {
    await page.route("**/api/discovery/airing?**", (route) => {
      const only = new URL(route.request().url()).searchParams.get("favorite") === "yes";
      const items = only ? [] : [{ subject_id: 3101, title: "星路观察局", weekday: 2, bangumi: "watching" }];
      return route.fulfill({
        json: {
          items, bangumi_linked: true, page: 1, complete: true, total: items.length,
          total_pages: items.length, status: "ready",
        },
      });
    });
    await page.route("**/api/discovery/3101/favorite", (route) =>
      route.fulfill({ status: 409, json: { detail: "收藏暂时无法保存" } }),
    );
    await page.goto("/#/wall?view=airing");
    const card = page.locator(".wall-posters .wall-card");
    const add = card.getByRole("button", { name: "收藏《星路观察局》", exact: true });
    await expect(add).toBeVisible();
    await expect(add).toHaveCSS("opacity", "1");
    const [art, tag, bgm] = await card.evaluate((el) =>
      [".posterart", ".wall-favorite", ".bgm-mark"].map((s) => el.querySelector(s)!.getBoundingClientRect().toJSON()),
    );
    expect(Math.abs(tag.x - art.x)).toBeLessThan(14);
    expect(Math.abs(tag.y - art.y)).toBeLessThan(14);
    expect(tag.y + tag.height <= bgm.y || tag.x + tag.width <= bgm.x).toBeTruthy();
    await add.tap();
    await expect(page.getByText(/收藏暂时无法保存/)).toBeVisible();
    await expect(add).toBeEnabled();
    await expect(add).toHaveAttribute("aria-pressed", "false");
    await expect(card.getByText("在看", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: /^筛选条件/ }).click();
    await page.getByLabel("本地收藏", { exact: true }).selectOption("yes");
    await expect(page.getByLabel("Bangumi 收藏", { exact: true })).toHaveValue("all");
    await expect(page.getByText("当前筛选范围内没有作品。")).toBeVisible();
  });

  test("浏览器误报没有鼠标时，实际用鼠标仍会收起未收藏的书签，改用触摸后恢复显示", async ({ page }) => {
    await page.goto("/#/wall");
    const poster = page.locator(".wall-posters .poster", { hasText: "星路观察局" });
    const add = page.getByRole("button", { name: "收藏《星路观察局》", exact: true });
    expect(await page.evaluate(() => matchMedia("(any-hover: hover)").matches)).toBe(false);
    await expect(add).toHaveCSS("opacity", "1");
    await page.mouse.move(1, 1);
    await expect(add).toHaveCSS("opacity", "0");
    await poster.scrollIntoViewIfNeeded();
    await poster.hover();
    await expect(add).toHaveCSS("opacity", "1");
    await page.mouse.move(1, 1);
    await expect(add).toHaveCSS("opacity", "0");
    await page.touchscreen.tap(2, 400);
    await expect(add).toHaveCSS("opacity", "1");
  });
});

test("不同条目可并行收藏，旧的在播页响应不能覆盖收藏结果", async ({ page }) => {
  const firstWrite = Promise.withResolvers<void>();
  const poll = Promise.withResolvers<void>();
  const saved = new Set<number>();
  const stamp = "2026-10-05T00:00:00Z";
  let reads = 0;
  await page.route("**/api/discovery/airing?**", async (route) => {
    const items = ["星路观察局", "轨道来信"].map((title, i) => ({
      title, subject_id: 3101 + i, weekday: 2, favorited_at: saved.has(3101 + i) ? stamp : null,
    }));
    const read = ++reads;
    if (read === 2) await poll.promise;
    await route.fulfill({
      headers: { "X-Wall-Read": String(read) },
      json: { items, page: 1, complete: true, total: 2, total_pages: 1, status: "ready", syncing: read === 1 },
    });
  });
  await page.route("**/api/discovery/*/favorite", async (route) => {
    const id = Number(route.request().url().split("/").at(-2));
    if (id === 3101) await firstWrite.promise;
    saved.add(id);
    await route.fulfill({ json: { subject_id: id, favorited_at: stamp } });
  });
  try {
    await page.goto("/#/wall?view=airing");
    await expect.poll(() => reads).toBe(2);
    const wall = page.locator(".wall-posters");
    const first = wall.getByRole("button", { name: "收藏《星路观察局》", exact: true });
    const firstPoster = wall.locator(".poster", { hasText: "星路观察局" });
    await firstPoster.scrollIntoViewIfNeeded();
    await firstPoster.hover();
    await first.click();
    await expect(first).toBeDisabled();
    await wall.locator(".poster", { hasText: "轨道来信" }).hover();
    await wall.getByRole("button", { name: "收藏《轨道来信》", exact: true }).click();
    const marked = wall.getByRole("button", { name: /^取消收藏/, pressed: true });
    await expect(marked).toHaveCount(1);
    firstWrite.resolve();
    await expect(marked).toHaveCount(2);
    const stale = page.waitForResponse((response) => response.headers()["x-wall-read"] === "2");
    poll.resolve();
    await (await stale).finished();
    await expect(marked).toHaveCount(2);
    await page.goto("/#/activity");
    await expect(wall).toHaveCount(0);
    await page.goBack();
    await expect(marked).toHaveCount(2);
  } finally {
    firstWrite.resolve();
    poll.resolve();
  }
});

test("旧默认值改为 TV，显式多选可保留；可直达任意页", async ({ page }) => {
  await page.addInitScript(() =>
    sessionStorage.setItem(
      "wall-filter",
      JSON.stringify({ year: 2026, months: "10,11,12", types: "TV,WEB" }),
    ),
  );
  await page.route("**/api/discovery?**", async (route) => {
    const url = new URL(route.request().url());
    url.searchParams.set("limit", "1");
    await route.fulfill({ response: await route.fetch({ url: url.href }) });
  });
  await page.goto("/#/wall");
  const nav = page.getByRole("navigation", { name: "海报墙分页" });
  await expect(nav).toContainText("第 1 / 4 页");
  const marginDifference = await nav.evaluate((el) => {
    const box = el.getBoundingClientRect();
    const first = el.firstElementChild!.getBoundingClientRect();
    const last = el.lastElementChild!.getBoundingClientRect();
    return Math.abs((first.left - box.left) - (box.right - last.right));
  });
  expect(marginDifference).toBeLessThan(2);
  await nav.getByRole("button", { name: "第 3 页", exact: true }).click();
  await expect(nav).toContainText("第 3 / 4 页");
  await expect(page.locator(".poster h3")).toHaveText(["轨道来信"]);
  await nav.getByLabel("跳转页码").fill("4");
  await nav.getByRole("button", { name: "跳转", exact: true }).click();
  await expect(page.locator(".poster h3")).toHaveText(["星路观察局"]);
  await nav.getByRole("button", { name: "第一页", exact: true }).click();
  await expect(nav).toContainText("第 1 / 4 页");
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await page.getByLabel("WEB", { exact: true }).check();
  await expect(nav).toContainText("第 1 / 6 页");
  await page.reload();
  await expect(page.getByLabel("WEB", { exact: true })).toBeChecked();
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("在播海报墙在滚入视口前加载前排，接近分页栏时预读同一星期的下一页和海报", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => sessionStorage.setItem("wall-weekday", "3"));
  const reads: string[] = [];
  const posters = new Set<string>();
  page.on("request", (request) => {
    const poster = new URL(request.url()).searchParams.get("wall-poster");
    if (poster) posters.add(poster);
  });
  await page.route("**/api/discovery/airing?**", async (route) => {
    const q = new URL(route.request().url()).searchParams;
    const current = Number(q.get("page"));
    reads.push(q.get("weekday") + "/" + current);
    // 模拟上方有多排片架，海报墙在浏览器原生懒加载范围以外。
    if (current === 1)
      await page.addStyleTag({ content: ".wall-view { padding-top: 3000px }" });
    const items = Array.from({ length: 24 }, (_, i) => {
      const id = (current - 1) * 24 + i + 1;
      return {
        subject_id: id,
        title: "周三新番 " + id,
        weekday: 3,
        poster: "/art/logo.svg?wall-poster=" + id,
      };
    });
    await route.fulfill({
      json: { items, page: current, total: 48, total_pages: 2, complete: true, status: "ready" },
    });
  });
  await page.goto("/#/wall?view=airing");
  const nav = page.getByRole("navigation", { name: "海报墙分页" });
  await expect(nav).toContainText("第 1 / 2 页");
  await expect.poll(() => posters.has("4")).toBe(true);
  expect(posters.has("24")).toBe(false);
  expect(reads).toEqual(["3/1"]);
  await nav.scrollIntoViewIfNeeded();
  // 翻页不改变滚动位置，首先看到的是靠近页码的最后一排。
  await expect.poll(() => posters.has("48")).toBe(true);
  await expect(nav).toContainText("第 1 / 2 页");
  await nav.getByRole("button", { name: "下一页" }).click();
  await expect(page.locator(".poster h3").last()).toHaveText("周三新番 48");
  await expect.poll(() => page.locator(".posterart img").last().evaluate(
    (img: HTMLImageElement) => img.complete && img.naturalWidth > 0,
  )).toBe(true);
  expect(reads).toEqual(["3/1", "3/2"]);
});

test("筛选浮层无查看结果按钮，点击外部自动收起；未满页和首次翻页时页码位置不跳动", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  let release = () => {};
  const secondPage = new Promise<void>((resolve) => (release = resolve));
  const data = Array.from({ length: 60 }, (_, i) => ({
    subject_id: 2000 + i,
    title: `稳定翻页测试 ${i + 1}`,
    type: "TV",
    date: "2025-01-12",
    score: 7.2,
    votes: 100,
  }));
  await page.route("**/api/discovery?**", async (route) => {
    const q = new URL(route.request().url()).searchParams;
    const size = Number(q.get("limit")) || 24;
    const current = Number(q.get("page")) || 1;
    // 预读可能早于点击，测完加载中的位置才放行。
    if (current === 2) await secondPage;
    await route.fulfill({
      json: {
        items: data.slice((current - 1) * size, current * size),
        total: data.length,
        page: current,
        total_pages: Math.ceil(data.length / size),
        complete: true,
        status: "ready",
      },
    });
  });
  await page.goto("/#/wall");
  await expect(page.locator(".wall-posters .poster")).toHaveCount(24);
  // 首页以主视觉开场，海报墙在其下：先滚到海报墙，再测页码栏的基准位置。
  await page.locator(".wall-view").evaluate((wall) => wall.scrollIntoView());
  const nav = page.getByRole("navigation", { name: "海报墙分页" });
  await nav.scrollIntoViewIfNeeded();
  const boxPage1 = (await nav.boundingBox())!;

  // 首次点击第二页：加载期间与加载完成后页码位置都应保持稳定。
  await nav.getByRole("button", { name: "第 2 页", exact: true }).click();
  await expect(page.locator(".wall-posters")).toHaveAttribute("aria-busy", "true");
  const boxLoading = (await nav.boundingBox())!;
  release();
  expect(Math.abs(boxLoading.y - boxPage1.y)).toBeLessThanOrEqual(1);
  expect(Math.abs(boxLoading.x - boxPage1.x)).toBeLessThanOrEqual(1);
  await expect(page.locator(".wall-posters .poster").first()).toHaveAttribute(
    "title",
    "稳定翻页测试 25",
  );
  const boxPage2 = (await nav.boundingBox())!;
  expect(Math.abs(boxPage2.y - boxPage1.y)).toBeLessThanOrEqual(1);

  // 点击未满页（第 3 页仅 12 项）：页码不吸附上去，保持与满页相同位置。
  await nav.getByRole("button", { name: "第 3 页", exact: true }).click();
  await expect(page.locator(".wall-posters .poster")).toHaveCount(12);
  const boxPage3 = (await nav.boundingBox())!;
  expect(Math.abs(boxPage3.y - boxPage1.y)).toBeLessThanOrEqual(1);

  // 筛选面板不再有「查看结果」按钮，点击旁边空白处立即收起。
  const filters = page.locator("#wall-filters");
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(filters).toBeVisible();
  await expect(filters.getByRole("button", { name: /查看结果/ })).toHaveCount(0);
  await page.mouse.click(80, 320);
  await expect(filters).toBeHidden();

  // 窄屏端：点击上方蒙层或关闭按钮即可收起底部抽屉。
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(filters).toBeVisible();
  await page.locator(".wall-veil").click({ position: { x: 195, y: 40 } });
  await expect(filters).toBeHidden();
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(filters).toBeVisible();
  await filters.getByRole("button", { name: "收起筛选" }).click();
  await expect(filters).toBeHidden();
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("当季在播：海报墙一键切换、按放送星期筛选，直达链接可用", async ({ page }) => {
  // 订阅页页头不再放「浏览当季在播」，当季在播从首页海报墙进。
  await page.goto("/#/tracking");
  await expect(page.getByRole("heading", { name: "订阅", exact: true, level: 1 })).toBeVisible();
  await expect(page.getByRole("button", { name: "浏览当季在播", exact: true })).toHaveCount(0);

  const airing: string[] = [];
  const seasonal: string[] = [];
  page.on("request", (req) => {
    if (req.url().includes("/api/discovery/airing")) airing.push(req.url());
    else if (req.url().includes("/api/discovery?")) seasonal.push(req.url());
  });
  await page.goto("/#/wall?view=airing");
  // 直达链接只在进入时生效，地址栏回到干净的 #/wall。
  await expect(page).toHaveURL(/#\/wall$/);
  const mode = page.getByRole("group", { name: "海报墙视图" });
  await expect(mode.getByRole("button", { name: "当季在播" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(page.getByTitle("数据来自 Bangumi 每日放送")).toHaveText("当季在播");
  await expect.poll(() => airing.length).toBeGreaterThan(0);
  expect(seasonal).toHaveLength(0);

  const days = page.getByRole("group", { name: "放送星期" });
  // 放送星期放在标题栏里，与按季浏览一样只有一行标题栏
  await expect(page.locator(".wall-heading").getByRole("group", { name: "放送星期" })).toBeVisible();
  const headingHeight = () =>
    page.locator(".wall-heading").evaluate((el) => el.getBoundingClientRect().height);
  const airingHeading = await headingHeight();
  await expect(days.getByRole("button", { name: "全部" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(days.locator(".is-today")).toHaveCount(1);
  const meta = page.locator(".wall-posters .poster .meta");
  await expect(meta.first()).toHaveText(/^周[一二三四五六日]/);
  const label = (await meta.first().innerText()).slice(0, 2);
  const index = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"].indexOf(label) + 1;
  await days.getByRole("button", { name: new RegExp("^" + label) }).click();
  await expect.poll(() => airing.at(-1)).toContain("weekday=" + index);
  // 新的一页回来之前上一屏还留着（变暗）。标签取自第一张卡，旧列表的第一张本来就是这一天，
  // 所以要等整屏都换成筛选后的结果再逐张核对，不然会读到还没换下的旧列表。
  await expect(page.locator(".wall-posters")).not.toHaveClass(/is-paging/);
  await expect
    .poll(async () => (await meta.allInnerTexts()).every((text) => text.startsWith(label)))
    .toBe(true);

  // 在播视图没有年份 / 季度；重新加载后仍停在当季在播。
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(page.getByLabel("年份", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("地区", { exact: true })).toHaveValue("JP");
  await page.keyboard.press("Escape");
  await page.reload();
  await expect(mode.getByRole("button", { name: "当季在播" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );

  await mode.getByRole("button", { name: "按季浏览" }).click();
  await expect(days).toHaveCount(0);
  expect(Math.abs((await headingHeight()) - airingHeading)).toBeLessThanOrEqual(1);
  await expect.poll(() => seasonal.length).toBeGreaterThan(0);
  await expect(page.getByTitle("数据来自 Bangumi 每日放送")).toHaveCount(0);

  // 海报墙已打开时，点到直达链接也会切过去。
  await page.evaluate(() => (location.hash = "#/wall?view=airing"));
  await expect(mode.getByRole("button", { name: "当季在播" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(page).toHaveURL(/#\/wall$/);
  await expect(days).toBeVisible();
});

test("当季在播在手机宽度下星期按钮一行排开且不横向滚动", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/wall?view=airing");
  const days = page.getByRole("group", { name: "放送星期" });
  await expect(days.getByRole("button")).toHaveCount(8);
  const layout = await days.evaluate((el) => ({
    tops: [...el.querySelectorAll("button")].map((b) => Math.round(b.getBoundingClientRect().top)),
    heights: [...el.querySelectorAll("button")].map((b) => Math.round(b.getBoundingClientRect().height)),
    scroll: el.scrollWidth - el.clientWidth,
    page: document.documentElement.scrollWidth - window.innerWidth,
  }));
  expect(new Set(layout.tops).size).toBe(1);
  expect(Math.max(...layout.heights)).toBeLessThan(36);
  expect(layout.scroll).toBe(0);
  expect(layout.page).toBe(0);
});

test("当季在播：某天只有几部也留着满页高度和页码，翻页不滚动，今天只换字色", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  const all = Array.from({ length: 60 }, (_, i) => ({
    subject_id: 3000 + i,
    title: `在播一致性 ${i + 1}`,
    poster: "/art/logo.svg?airing=" + (i + 1),
    type: "TV",
    date: "2026-10-01",
    weekday: (i % 7) + 1,
    score: 7.1,
    votes: 100,
  }));
  const weekdayPage = Promise.withResolvers<void>();
  await page.route("**/api/discovery/airing?**", async (route) => {
    const q = new URL(route.request().url()).searchParams;
    const size = Number(q.get("limit")) || 24;
    const current = Number(q.get("page")) || 1;
    const weekday = Number(q.get("weekday") || 0);
    // 单看某一天时只有三部，一行都排不满；测完第一次切过去时的加载过程才放行。
    const pool = weekday ? all.filter((c) => c.weekday === weekday).slice(0, 3) : all;
    if (weekday) await weekdayPage.promise;
    await route.fulfill({
      json: {
        items: pool.slice((current - 1) * size, current * size),
        total: pool.length,
        page: current,
        total_pages: Math.max(1, Math.ceil(pool.length / size)),
        complete: true,
        status: "ready",
      },
    });
  });
  const nextCover = page.waitForRequest("**/art/logo.svg?airing=25");
  await page.goto("/#/wall?view=airing");
  const nav = page.getByRole("navigation", { name: "海报墙分页" });
  const posters = page.locator(".wall-posters .poster");
  const grid = page.locator(".wall-posters");
  await expect(nav).toContainText(/第 1 \/ \d+ 页/);
  const full = await posters.count();
  // 像截图里那样：海报墙标题停在视口中部，页码胶囊贴在视口底部。
  await page
    .locator(".wall-view")
    .evaluate((wall) => scrollTo(0, wall.getBoundingClientRect().top + scrollY - 420));
  // 桌面端页码吸附在视口底部，此处能看到的是首排，预读也要从首排开始。
  await nextCover;
  const scrolled = await page.evaluate(() => scrollY);
  const fullHeight = (await grid.boundingBox())!.height;
  const navBox = (await nav.boundingBox())!;

  // 点页码只换内容，不把页面拽到海报墙顶上或底下。
  await nav.getByRole("button", { name: "第 2 页", exact: true }).click();
  await expect(nav).toContainText(/第 2 \/ \d+ 页/);
  await expect(posters.first()).toHaveAttribute("title", `在播一致性 ${full + 1}`);
  expect(Math.abs((await page.evaluate(() => scrollY)) - scrolled)).toBeLessThanOrEqual(1);

  // 选一个不是今天的日子：只有三部，也保留和满页一样的高度与页码位置。
  const days = page.getByRole("group", { name: "放送星期" });
  const dayButtons = days.getByRole("button");
  const today = days.locator('[aria-current="date"]');
  await expect(today).toHaveCount(1);
  const todayLabel = (await today.innerText()).trim();
  const other = ["周一", "周二"].find((label) => label !== todayLabel)!;
  await days.getByRole("button", { name: other, exact: true }).click();
  // 第一次点这一天、数据还没回来：留着上一屏，不闪成一整页骨架屏，页码也不消失。
  await expect(grid).toHaveAttribute("aria-busy", "true");
  expect(await page.locator(".poster-skeleton").count()).toBe(0);
  expect(await posters.count()).toBe(full);
  await expect(nav).toBeVisible();
  weekdayPage.resolve();
  await expect(posters).toHaveCount(3);
  await expect(nav).toContainText("第 1 / 1 页");
  await expect(nav.getByRole("button", { name: "第 1 页", exact: true })).toHaveAttribute(
    "aria-current",
    "page",
  );
  expect(Math.abs((await grid.boundingBox())!.height - fullHeight)).toBeLessThanOrEqual(1);
  expect(Math.abs((await nav.boundingBox())!.y - navBox.y)).toBeLessThanOrEqual(1);
  expect(Math.abs((await page.evaluate(() => scrollY)) - scrolled)).toBeLessThanOrEqual(1);

  // 「今天」不再写出来：八个按钮一样宽，今天只靠字色区分，选中后换一种字色仍然醒目。
  await expect(days).not.toContainText("今天");
  const widths = await dayButtons.evaluateAll((list) =>
    list.map((b) => Math.round(b.getBoundingClientRect().width)),
  );
  expect(Math.max(...widths) - Math.min(...widths)).toBeLessThanOrEqual(1);
  const color = (label: string) =>
    days
      .getByRole("button", { name: label, exact: true })
      .evaluate((b) => getComputedStyle(b).color);
  const plain = ["周三", "周四", "周五"].find((label) => label !== todayLabel)!;
  expect(await color(todayLabel)).not.toBe(await color(plain));
  const chosenOther = await color(other);
  await today.click();
  await expect(today).toHaveAttribute("aria-pressed", "true");
  await expect.poll(() => color(todayLabel)).not.toBe(chosenOther);
  expect(Math.abs((await page.evaluate(() => scrollY)) - scrolled)).toBeLessThanOrEqual(1);
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("入库片源五态角标、旧会话兼容、未连 Plex 空态、组合筛选与在播重置清零星期", async ({
  page,
}) => {
  // 模拟升级前缺少 source_tier 字段的旧会话状态
  await page.addInitScript(() => {
    sessionStorage.setItem(
      "wall-v3-filter",
      JSON.stringify({
        year: 2026,
        months: "10,11,12",
        types: "TV",
        region: "JP",
        downloaded: "all",
        score_min: "",
        score_max: "",
        votes_min: "",
        sort: "score_desc",
      }),
    );
  });

  const sampleCards = [
    {
      subject_id: 9101,
      title: "蓝光证明片",
      type: "TV",
      date: "2026-10-01",
      weekday: 4,
      score: 8.8,
      votes: 500,
      regions: ["JP"],
      plex_downloaded: true,
      plex_count: 12,
      plex_source_tier: "bd",
      plex_source_reason: "mkv_external_sub",
      in_library: true,
      library_source: "bd",
      library_source_reason: "mkv_external_sub",
      library_source_count: 12,
    },
    {
      subject_id: 9102,
      title: "蓝光未证实总集数片",
      type: "TV",
      date: "2026-10-02",
      weekday: 5,
      score: 8.5,
      votes: 420,
      regions: ["JP"],
      plex_downloaded: true,
      plex_count: 12,
      plex_source_tier: "unknown",
      in_library: true,
      library_source: "bd",
      library_source_reason: "app_ledger",
      library_source_count: null,
    },
    {
      subject_id: 9103,
      title: "本地网源片",
      type: "TV",
      date: "2026-10-03",
      weekday: 6,
      score: 8.2,
      votes: 310,
      regions: ["JP"],
      plex_downloaded: false,
      plex_count: 0,
      plex_source_tier: null,
      in_library: true,
      library_source: "web",
      library_source_reason: "mp4_hardsub",
      library_source_count: 6,
      archive_badge: {
        collection_id: "c_track",
        kind: "tracking",
        lifecycle: "tracking",
        published: 6,
        ready: 5,
        total: 12,
        paused: false,
        source_tier: "web",
      },
    },
    {
      subject_id: 9104,
      title: "混合片源片",
      type: "TV",
      date: "2026-10-04",
      weekday: 7,
      score: 8.0,
      votes: 280,
      regions: ["JP"],
      plex_downloaded: true,
      plex_count: 8,
      plex_source_tier: "mixed",
      in_library: true,
      library_source: "mixed",
      library_source_count: null,
      archive_badge: {
        collection_id: "c_paused",
        kind: "tracking",
        lifecycle: "tracking",
        published: 8,
        ready: 8,
        total: 12,
        paused: true,
        source_tier: "web",
      },
    },
    {
      subject_id: 9105,
      title: "未知片源已入库片",
      type: "TV",
      date: "2026-10-05",
      weekday: 1,
      score: 7.7,
      votes: 200,
      regions: ["JP"],
      plex_downloaded: false,
      plex_count: 0,
      plex_source_tier: null,
      in_library: true,
      library_source: "unknown",
      library_source_count: null,
      bangumi: "watching",
      favorited_at: "2026-10-01T00:00:00Z",
      archive_badge: {
        collection_id: "c_unk",
        kind: "tracking",
        lifecycle: "aired",
        published: 12,
        ready: 12,
        total: 24,
        paused: false,
        source_tier: "unknown",
      },
    },
    {
      subject_id: 9106,
      title: "未入库新番",
      type: "TV",
      date: "2026-10-06",
      weekday: 2,
      score: 7.5,
      votes: 180,
      regions: ["JP"],
      plex_downloaded: false,
      plex_count: 0,
      plex_source_tier: null,
      in_library: false,
      library_source: null,
      library_source_count: null,
    },
  ];

  const filterSample = (url: URL) => {
    const tier = url.searchParams.get("source_tier") || "all";
    const wd = Number(url.searchParams.get("weekday") || 0);
    const minScore = Number(url.searchParams.get("score_min") || 0);
    return sampleCards.filter((c) => {
      if (wd && c.weekday !== wd) return false;
      if (minScore && (c.score ?? 0) < minScore) return false;
      if (tier === "bd") return c.library_source === "bd" || c.library_source === "mixed";
      if (tier === "web") return c.library_source === "web" || c.library_source === "mixed";
      if (tier === "unknown") return c.library_source === "unknown";
      if (tier === "none") return !c.in_library;
      return true;
    });
  };

  await page.route("**/api/discovery?**", async (route) => {
    const items = filterSample(new URL(route.request().url()));
    await route.fulfill({
      json: {
        items,
        preview_items: [],
        total: items.length,
        page: 1,
        total_pages: 1,
        complete: true,
        status: "ready",
        plex: { state: "unconfigured", message: "请先在设置中连接 Plex 媒体服务器" },
      },
    });
  });

  await page.route("**/api/discovery/airing?**", async (route) => {
    const items = filterSample(new URL(route.request().url()));
    await route.fulfill({
      json: {
        items,
        preview_items: [],
        total: items.length,
        page: 1,
        total_pages: 1,
        complete: true,
        status: "ready",
        today_weekday: 4,
        plex: { state: "unconfigured", message: "请先在设置中连接 Plex 媒体服务器" },
      },
    });
  });

  await page.goto("/#/wall");
  await expect(page.locator(".poster")).toHaveCount(6);

  // 验证简洁胶囊角标文案与无障碍描述（仅展示 BD / WEB / BD/WEB，不再出现已入库/未知字样，保留悬停依据与追更进度）
  const bdCard = page.locator(".poster", { hasText: "蓝光证明片" });
  const bdRibbon = bdCard.getByRole("img", { name: "Plex 已下载本季度 12 集" });
  await expect(bdRibbon).toHaveText("BD");
  await expect(bdRibbon).toHaveAccessibleDescription(/BD（MKV \+ 外挂字幕）/);

  const bdUnproven = page.locator(".poster", { hasText: "蓝光未证实总集数片" });
  await expect(bdUnproven.locator(".plex-check")).toHaveText("BD");
  await expect(bdUnproven.locator(".plex-check")).toHaveAttribute(
    "title",
    /Plex 在库 12 集/,
  );

  const webCard = page.locator(".poster", { hasText: "本地网源片" });
  await expect(webCard.locator(".library-check")).toHaveText("WEB");
  // 追更进度按就绪的集数算，和片库、订阅页一致。
  await expect(webCard.locator(".archive-badge")).toHaveText("追更中 5/12");

  const mixedCard = page.locator(".poster", { hasText: "混合片源片" });
  await expect(mixedCard.locator(".plex-check")).toHaveText("BD/WEB");
  await expect(mixedCard.locator(".archive-badge")).toHaveText("追更已暂停");

  // 片源胶囊在海报右上角、不带对勾；同一角上的片单状态排在它下面。
  const webPill = webCard.locator(".library-check");
  await expect(webPill).toHaveClass(/source-pill-web/);
  await expect(webPill.locator(".icon, svg")).toHaveCount(0);
  const art = (await webCard.locator(".posterart").boundingBox())!;
  const pill = (await webPill.boundingBox())!;
  const status = (await webCard.locator(".archive-badge").boundingBox())!;
  expect(art.x + art.width - (pill.x + pill.width)).toBeLessThan(12);
  expect(pill.y - art.y).toBeLessThan(12);
  expect(status.y).toBeGreaterThanOrEqual(pill.y + pill.height);
  expect(Math.abs(status.x + status.width - (pill.x + pill.width))).toBeLessThan(1);

  // 片源没认出来的不贴胶囊，入库这件事只告诉读屏。
  const unknown = page.locator(".poster", { hasText: "未知片源已入库片" });
  await expect(unknown.locator(".library-check")).toHaveCount(0);
  await expect(unknown.locator(".sr-only")).toHaveText(/本地片库：片源未知/);
  // 没收齐就取消了订阅，不能说成「已完结」。
  await expect(unknown.locator(".archive-badge")).toHaveText("已停止追更 12/24");
  // 手机上这是最长的角标，不压到左边的书签和 Bangumi 状态。
  const desktop = page.viewportSize()!;
  await page.setViewportSize({ width: 360, height: 800 });
  const [stopped, ...left] = await page.locator(".wall-card", { has: unknown }).evaluate((el) =>
    [".archive-badge", ".wall-favorite", ".bgm-mark"].map((s) => el.querySelector(s)!.getBoundingClientRect().toJSON()),
  );
  for (const mark of left) {
    expect(mark.right <= stopped.left || mark.bottom <= stopped.top || mark.top >= stopped.bottom).toBe(true);
  }
  await page.setViewportSize(desktop);

  await expect(
    page.locator(".poster", { hasText: "未入库新番" }).locator(".plex-check, .library-check"),
  ).toHaveCount(0);

  // 未连接 Plex 时仍可按入库片源与评分组合筛选；空态显示普通空结果而非 Plex 未连接报错
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await expect(page.getByLabel("入库片源", { exact: true })).toHaveValue("all");
  await page.getByLabel("入库片源", { exact: true }).selectOption("bd");
  await expect(page.locator(".poster")).toHaveCount(3);
  await page.getByLabel("最低评分", { exact: true }).fill("9.5");
  await expect(page.getByText("当前筛选范围内没有作品。")).toBeVisible();
  await expect(page.getByText("请先在设置中连接 Plex 媒体服务器")).toHaveCount(0);

  // 切至当季在播、选择周四并触发空态后，点击「重置筛选」应同时清零星期与入库片源
  await page.keyboard.press("Escape");
  await page.getByRole("group", { name: "海报墙视图" }).getByRole("button", { name: "当季在播" }).click();
  const days = page.getByRole("group", { name: "放送星期" });
  await days.getByRole("button", { name: /^周四/ }).click();
  await expect(days.getByRole("button", { name: /^周四/ })).toHaveAttribute("aria-pressed", "true");
  await page.locator(".wall-catalog").getByRole("button", { name: "重置筛选" }).click();
  await expect(days.getByRole("button", { name: "全部" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator(".poster")).toHaveCount(6);
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("片库在同一列表展示追更、下载、整理和已就绪作品，支持查找和交叉筛选", async ({
  page,
}) => {
  await libraryAsList(page);
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    await route.fulfill({
      json: {
        items: [
          order("c1", "星轨 BD 归档", { source_tier: "bd", readiness: readiness(true, "watched") }),
          order("c2", "潮汐 WEB 追更", {
            kind: "tracking",
            lifecycle: "tracking",
            source_tier: null,
            report: { complete: false, issues: [] },
            progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
            download_progress: { count: 0, known: 0, fraction: null, statuses: [] },
            subscription: { enabled: true, status: "active", subgroup: "喵萌", last_error: "" },
            readiness: readiness(false, null, "waiting"),
          }),
          order("c3", "混合归档片", { source_tier: "mixed", readiness: readiness(true, "watching") }),
          order("c4", "片源未知旧藏", { source_tier: "unknown", readiness: readiness(true, "unwatched") }),
          order("c5", "显式空片源未入库", {
            lifecycle: "collecting",
            source_tier: null,
            report: { complete: false, source_tier: "bd", issues: [] },
            download_progress: { count: 1, known: 1, completed_bytes: 33, total_bytes: 100, fraction: 0.33, statuses: ["downloading"] },
            progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
            readiness: readiness(false, null, "downloading"),
          }),
          order("c6", "已暂停追更片", {
            kind: "tracking",
            lifecycle: "tracking",
            source_tier: null,
            report: { complete: false, issues: [] },
            progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
            download_progress: { count: 0, known: 0, fraction: null, statuses: [] },
            subscription: { enabled: false, status: "paused", subgroup: "喵萌", last_error: "" },
            readiness: readiness(false, null, "waiting"),
          }),
          order("c7", "等待整理的整季", {
            lifecycle: "collecting",
            source_tier: null,
            report: { complete: false, issues: [] },
            progress: { total: 12, downloaded: 12, subtitled: 0, published: 0, waived: 0 },
            readiness: readiness(false, null, "organizing"),
          }),
          // 从 Plex 认领到追番目录、集数不全：没追更过。
          order("c8", "导入的缺集旧番", {
            kind: "tracking",
            lifecycle: "collecting",
            source_tier: null,
            report: { complete: false, issues: [] },
            progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
            download_progress: { count: 0, known: 0, fraction: null, statuses: [] },
            readiness: readiness(false, null, "waiting"),
          }),
        ],
      },
    });
  });

  await page.goto("/#/collections");
  const watchGroup = page.getByRole("group", { name: "按观看进度筛选" });
  const sourceGroup = page.getByRole("group", { name: "按片源筛选" });

  const list = page.locator(".download-list");
  await expect(list).toHaveCount(1);
  await expect(list.locator(":scope > .download-card")).toHaveCount(8);
  await expect(page.getByText("8 部作品", { exact: true })).toBeVisible();
  const tracking = list.locator(".download-card", { hasText: "潮汐 WEB 追更" });
  await expect(tracking).toContainText("追更中 0/12");
  await expect(tracking).toContainText("追更中 12 集");
  const downloading = list.locator(".download-card", { hasText: "显式空片源未入库" });
  await expect(downloading.getByRole("progressbar", { name: "下载进度" })).toHaveAttribute("value", "33");
  await expect(downloading.locator(".source-pill")).toHaveCount(0);
  await expect(list.locator(".download-card", { hasText: "等待整理的整季" })).toContainText("整理中 12 集");
  const paused = list.locator(".download-card", { hasText: "已暂停追更片" });
  await expect(paused).toContainText("追更已暂停");
  await expect(paused).toContainText("已暂停 12 集");
  await expect(list.locator(".download-card", { hasText: "导入的缺集旧番" }).locator(".pill")).toHaveText("待选片源");
  await expect(watchGroup.getByRole("button", { name: /^全部/ })).toContainText("8");
  await expect(watchGroup.getByRole("button", { name: /^没看过/ })).toContainText("1");
  await expect(watchGroup.getByRole("button", { name: /^在看/ })).toContainText("1");
  await expect(watchGroup.getByRole("button", { name: /^已看完/ })).toContainText("1");
  await expect(sourceGroup.getByRole("button", { name: /^全部片源/ })).toContainText("8");
  await expect(sourceGroup.getByRole("button", { name: /^BD/ })).toContainText("2");
  await expect(sourceGroup.getByRole("button", { name: /^WEB/ })).toContainText("1");
  await expect(sourceGroup.getByRole("button", { name: /^片源未知/ })).toContainText("6");

  // 连着 Plex 时，卡片直接说 Plex 里的状态和看到哪了
  const mixed = page.locator(".download-card", { hasText: "混合归档片" });
  await expect(mixed.getByRole("group", { name: "Plex 就绪 12/12" })).toBeVisible();
  await expect(mixed).toContainText("已看 5 集");
  // 全部就绪不贴胶囊：片名后面跟一个 Plex 配色的就绪标记
  await expect(mixed.getByRole("heading").getByRole("img", { name: "Plex 就绪" })).toBeVisible();
  await expect(mixed.locator(".pill", { hasText: "Plex 就绪" })).toHaveCount(0);
  await expect(mixed.locator(".source-pill")).toHaveText("BD/WEB");
  await expect(
    page.locator(".download-card", { hasText: "片源未知旧藏" }).locator(".source-pill"),
  ).toHaveCount(0);

  // 点「已看完」后，片源按钮的计数按它交叉重算
  await watchGroup.getByRole("button", { name: /^已看完/ }).click();
  await expect(page.locator(".download-card")).toHaveCount(1);
  await expect(sourceGroup.getByRole("button", { name: /^BD/ })).toContainText("1");
  await expect(sourceGroup.getByRole("button", { name: /^WEB/ })).toContainText("0");
  await expect(sourceGroup.getByRole("button", { name: /^片源未知/ })).toContainText("0");

  // 重置后，搜索也能找到尚未收到第一集的订阅。
  await sourceGroup.getByRole("button", { name: /^片源未知/ }).click();
  await expect(page.getByText("这里没有符合条件的片单。")).toBeVisible();
  await page.getByRole("button", { name: "重置筛选" }).click();
  await expect(list.locator(".download-card")).toHaveCount(8);
  await page.getByRole("searchbox", { name: "按片名查找" }).fill("潮汐");
  await expect(list.locator(".download-card")).toHaveCount(1);
  await expect(tracking).toBeVisible();
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("作品详情页展示片源识别依据并支持手动切换 自动 / BD / DVD / WEB", async ({ page }) => {
  let override: "bd" | "dvd" | "web" | null = null;
  const buildState = () => ({
    subject_id: 3301,
    in_library: true,
    plex_downloaded: true,
    plex_count: 12,
    plex_source_tier: "web",
    plex_source_reason: "mkv_softsub",
    library_source: override ?? "web",
    library_source_auto: "web",
    library_source_override: override,
    library_source_reason: override ? "manual" : "mkv_softsub",
    library_source_count: override ? null : 12,
  });

  await page.route("**/api/works/tmdb/tv/900001/episodes**", async (route) => {
    const res = await route.fetch();
    const data = await res.json();
    data.subject_library = buildState();
    await route.fulfill({ response: res, json: data });
  });
  await page.route("**/api/discovery/3301/source-tier", async (route) => {
    const body = route.request().postDataJSON();
    override = body.tier === "auto" ? null : body.tier;
    await route.fulfill({ json: buildState() });
  });

  await page.goto("/#/work/tmdb/tv/900001?subject=3301&order=aired");
  const bar = page.locator(".work-source-bar");
  await expect(bar.locator(".source-pill")).toHaveText("WEB");
  await expect(bar).toContainText("MKV 内封字幕");

  const switcher = page.getByRole("group", { name: "调整已入库片源" });
  await expect(switcher.getByRole("button", { name: "自动" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await switcher.getByRole("button", { name: "BD" }).click();
  await expect(bar.locator(".source-pill")).toHaveText("BD");
  await expect(bar).toContainText("手动指定");
  await expect(bar).toContainText("自动识别：WEB");

  await switcher.getByRole("button", { name: "DVD" }).click();
  await expect(bar.locator(".source-pill")).toHaveText("DVD");
  await expect(bar.locator(".source-pill")).toHaveClass(/source-pill-dvd/);
  await expect(bar).toContainText("手动指定");

  await switcher.getByRole("button", { name: "自动" }).click();
  await expect(bar.locator(".source-pill")).toHaveText("WEB");
  await expect(bar).toContainText("MKV 内封字幕");

  // 切换到第 2 季时，应锁定原第 1 季海报条目的手动片源开关并提示范围不一致（P1-9）
  await page.getByLabel("下载季").selectOption("2");
  await expect(switcher.getByRole("button", { name: "BD" })).toBeDisabled();
  await expect(bar).toContainText("当前预览的季集与原海报条目范围不一致");
  await page.getByLabel("下载季").selectOption("1");
  await expect(switcher.getByRole("button", { name: "BD" })).toBeEnabled();
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("读完这一季，同一年的邻季已经备好，点箭头切过去不用再等服务器", async ({ page }) => {
  const asked: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/api/discovery?"))
      asked.push(new URL(request.url()).searchParams.get("months") || "");
  });
  // 留在同一年里：冬季往后翻，其余往前翻。
  const quarter = Math.floor(new Date().getMonth() / 3);
  const target = quarter > 0 ? quarter - 1 : quarter + 1;
  const months = [1, 2, 3].map((m) => target * 3 + m).join(",");
  await page.route("**/api/discovery?**", async (route) => {
    if (new URL(route.request().url()).searchParams.get("months") !== months)
      return route.continue();
    const response = await route.fetch();
    const data = await response.json();
    data.items[0].poster = "/neighbour.svg";
    await route.fulfill({ response, json: data });
  });
  await page.route("**/neighbour.svg", (route) =>
    route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg"/>' }),
  );
  const ready = page.waitForResponse(
    (response) =>
      response.url().includes("/api/discovery?") &&
      new URL(response.url()).searchParams.get("months") === months,
  );
  await page.goto("/#/wall");
  await expect(page.locator(".wall-posters .poster").first()).toBeVisible();
  await (await ready).finished();
  const arrow = page.getByRole("button", { name: quarter > 0 ? "上一季" : "下一季", exact: true });
  const poster = page.waitForRequest("**/neighbour.svg", { timeout: 5000 });
  await arrow.hover();
  await poster;
  // Playwright 的 visible 也会匹配完全透明的卡片。记录换卡时的首帧，避免等动画结束才检查。
  const firstFrame = await page.locator(".wall-posters").evaluateHandle((grid) => {
    const sample: number[] = [];
    const observer = new MutationObserver(() => {
      const cards = grid.querySelectorAll(".poster");
      if (!cards.length) return;
      observer.disconnect();
      sample.push(...Array.from(cards, (card) => Number(getComputedStyle(card).opacity)));
    });
    observer.observe(grid, { childList: true });
    return sample;
  });
  await arrow.click();
  await expect(page.locator(".wall-stepper p")).toContainText(
    ["冬季", "春季", "夏季", "秋季"][target],
  );
  await expect(page.locator(".wall-posters .poster").first()).toBeVisible();
  await expect(page.locator(".wall-posters")).not.toHaveClass(/is-paging/);
  const opacity = await firstFrame.jsonValue();
  expect(opacity.length).toBeGreaterThan(0);
  expect(Math.min(...opacity)).toBe(1);
  // 预读的那一次之后，切过去时没有再问服务器。
  expect(asked.filter((m) => m === months)).toHaveLength(1);
});

test("切季遇到目录同步时保留上一屏，收到空结果后清除旧卡片", async ({ page }) => {
  let syncing = true;
  await page.addInitScript(() => {
    sessionStorage.setItem("wall-v3-filter", JSON.stringify({ year: 2026, months: "1,2,3" }));
  });
  await page.route("**/api/discovery?**", (route) => {
    const winter = new URL(route.request().url()).searchParams.get("months") === "1,2,3";
    const waiting = !winter && syncing;
    return route.fulfill({ json: {
      status: waiting ? "syncing" : "ready",
      syncing: waiting,
      message: waiting ? "正在同步春季目录" : "",
      items: winter ? [{ subject_id: 1001, title: "冬季作品" }] : [],
    } });
  });
  await page.goto("/#/wall");
  const grid = page.locator(".wall-posters");
  await expect(grid).toContainText("冬季作品");
  await page.getByRole("button", { name: "下一季", exact: true }).click();
  await expect(page.getByText("正在同步春季目录")).toBeVisible();
  await expect(grid).toHaveAttribute("aria-busy", "true");
  expect(await grid.textContent()).toContain("冬季作品");
  syncing = false;
  await expect(page.getByText("当前筛选范围内没有作品。")).toBeVisible();
  await expect(grid.locator(".poster")).toHaveCount(0);
});
