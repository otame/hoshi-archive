import { expect, test } from "@playwright/test";

const PIXEL = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
  "base64",
);
// 斩服少女（Kill la Kill）在 TMDB 上的编号。
const KLK = "60728";
const TMDB_LOGO = /^https:\/\/image\.tmdb\.org\/t\/p\/w500\/[\w-]+\.png$/;
const TMDB_WIDE = /^https:\/\/image\.tmdb\.org\/t\/p\/w1280\/[\w-]+\.jpg$/;

test.describe("演示片库：从 TMDB 刮削的 TRIGGER 作品", () => {
  test.use({ baseURL: process.env.ANIMEBD_E2E_SHOWCASE });

  test("首页以通栏主视觉开场：标题 Logo、翻页、片架，海报墙仍在其下", async ({ page }) => {
    await page.goto("/#/wall");
    const hero = page.getByRole("region", { name: "精选" });
    await expect(hero).toBeVisible();
    // 主视觉顶到页面最上方，左右铺满。
    await expect.poll(async () => (await hero.boundingBox())!.y).toBeLessThanOrEqual(1);
    expect((await hero.boundingBox())!.width).toBeGreaterThanOrEqual(
      page.viewportSize()!.width - 20,
    );

    const slides = hero.getByRole("button", { name: /^精选 \d+：/ });
    expect(await slides.count()).toBeGreaterThanOrEqual(3);
    await hero.getByRole("button", { name: /^精选 \d+：斩服少女$/ }).click();
    // 标题以刮削到的 Logo 呈现，读屏和测试仍能读到作品名。
    const title = hero.getByRole("heading", { level: 2, name: "斩服少女" });
    await expect(title).toBeVisible();
    await expect(title.locator("img")).toHaveAttribute("src", TMDB_LOGO);
    await expect(hero.locator(".spot-slide.is-active .spot-wide")).toHaveAttribute(
      "src",
      TMDB_WIDE,
    );
    // 这里不播放：还没收的作品，主按钮就是去收它。
    await expect(hero.locator(".spot-standing")).toHaveText("未收");
    await expect(hero.getByRole("link", { name: "订阅追更" })).toHaveAttribute(
      "href",
      /^#\/subjects\/\d+$/,
    );
    // 方向键翻页。
    await page.keyboard.press("ArrowRight");
    await expect(title).toHaveCount(0);
    await page.keyboard.press("ArrowLeft");
    await expect(title).toBeVisible();

    const chart = page.getByRole("region", { name: "本季口碑榜" });
    await expect(chart.getByRole("link").nth(3)).toBeVisible();
    await expect(chart.locator(".shelf-rank").first()).toHaveText("1");

    // 海报墙原有的操作都还在，从主视觉可以一步滑下去。
    await hero.getByRole("link", { name: "浏览本季新番" }).click();
    await expect(page.getByRole("button", { name: "上一季" })).toBeInViewport();
    await expect(page.locator(".wall-posters .poster").first()).toBeVisible();

    // 主视觉里的作品点进去，落在它匹配到的 TMDB 作品页。
    await page.goto("/#/wall");
    await hero.getByRole("button", { name: /^精选 \d+：斩服少女$/ }).click();
    await hero.getByRole("link", { name: "订阅追更" }).click();
    await expect(page).toHaveURL(new RegExp(`#/work/tmdb/tv/${KLK}\\?subject=\\d+`));
    await expect(page.getByRole("heading", { level: 1, name: "斩服少女" })).toBeVisible();
  });

  test("历年的海报墙和搜索都是 TRIGGER 的作品", async ({ page }) => {
    const wall = await page.request.get("/api/discovery?year=2013&types=TV,Movie,OVA,WEB");
    const titles = (await wall.json()).items.map((item: { title: string }) => item.title);
    expect(titles).toContain("斩服少女");
    expect(titles).toContain("小魔女学园");
    const found = await page.request.get("/api/works?provider=tmdb&q=promare");
    expect((await found.json()).items[0]).toMatchObject({ title: "普罗米亚", kind: "movie" });
    // 测试用的虚构条目不在演示片库里。
    const fictional = await page.request.get("/api/works?provider=tmdb&q=星轨档案");
    expect((await fictional.json()).items).toHaveLength(0);
  });

  test("作品页显示标题 Logo，可在「标题样式」里改选、上传、改回文字", async ({ page }) => {
    await page.goto(`/#/work/tmdb/tv/${KLK}`);
    const banner = page.getByRole("region", { name: "主视觉" });
    const heading = page.getByRole("heading", { level: 1, name: "斩服少女" });
    await expect(heading).toBeVisible();
    const logo = banner.locator("h1 img");
    await expect(logo).toHaveAttribute("src", TMDB_LOGO);
    const chinese = await logo.getAttribute("src");
    await expect(banner.locator(".spot-wide")).toHaveAttribute("src", TMDB_WIDE);

    await banner.hover();
    await banner.getByRole("button", { name: "标题样式" }).click();
    const dialog = page.getByRole("dialog", { name: "标题样式" });
    await expect(dialog.getByRole("button", { name: "自动选择", exact: true })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await expect(dialog.getByRole("button", { name: "Logo 1（中文）" })).toBeVisible();
    try {
      await dialog.getByRole("button", { name: "Logo 2（日文）" }).click();
      await expect(logo).toHaveAttribute("src", TMDB_LOGO);
      await expect(logo).not.toHaveAttribute("src", chinese!);

      await dialog.getByLabel("上传 Logo ").setInputFiles({
        name: "logo.png",
        mimeType: "image/png",
        buffer: PIXEL,
      });
      await expect(dialog.getByRole("button", { name: "自定义 Logo" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
      await expect(logo).toHaveAttribute("src", /^\/api\/artwork\/custom\/[a-f0-9]{32}\.png$/);

      await dialog.getByRole("button", { name: "只用文字标题" }).click();
      await expect(logo).toHaveCount(0);
      await expect(banner.locator("h1")).toHaveText("斩服少女");

      await dialog.getByLabel(" Logo 图片地址").fill("http://example.com/logo.png");
      await dialog.getByRole("button", { name: "使用" }).first().click();
      await expect(dialog.getByText("标题 Logo 需要 https 图片地址或已上传的图片")).toBeVisible();
    } finally {
      // 演示服务在各用例间共用，把这部作品恢复为自动。
      await dialog.getByRole("button", { name: "自动选择", exact: true }).click();
      await expect(logo).toHaveAttribute("src", chinese!);
    }
    await dialog.getByRole("button", { name: "完成" }).click();
    await expect(dialog).toBeHidden();
    await expect(heading).toBeVisible();
  });

  test("只有 Logo 没有横幅的作品用矮色带，没有图的作品保持文字标题", async ({ page }) => {
    const art = `**/api/works/tmdb/tv/${KLK}/artwork`;
    await page.route(art, async (route) => {
      const found = await (await route.fetch()).json();
      await route.fulfill({ json: { ...found, backdrop: null, backdrop_full: null } });
    });
    await page.goto(`/#/work/tmdb/tv/${KLK}`);
    const banner = page.getByRole("region", { name: "主视觉" });
    await expect(banner).toHaveClass(/is-plain/);
    await expect(banner.locator("h1 img")).toHaveAttribute("src", TMDB_LOGO);

    await page.unroute(art);
    await page.route(art, (route) =>
      route.fulfill({
        json: { logo: null, logo_mode: "auto", backdrop: null, backdrop_full: null, backdrop_custom: false },
      }),
    );
    await page.reload();
    await expect(page.getByRole("heading", { level: 1, name: "斩服少女" })).toBeVisible();
    await expect(page.getByRole("region", { name: "主视觉" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "标题样式" })).toBeVisible();
  });

  test("手机宽度下主视觉与片架不撑出横向滚动", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/#/wall");
    await expect(page.getByRole("region", { name: "精选" })).toBeVisible();
    await expect(page.getByRole("region", { name: "本季口碑榜" })).toBeVisible();
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth),
    ).toBeLessThanOrEqual(0);
    // 片架自己可以横向滑动。
    expect(
      await page
        .locator(".shelf-ranked .shelf-row")
        .evaluate((row) => row.scrollWidth > row.clientWidth),
    ).toBe(true);
  });
});

test("没有刮削到图的作品，主视觉退回海报和文字标题", async ({ page }) => {
  // 默认的测试服务用虚构条目，它们没有 Logo 和横幅。
  await page.goto("/#/wall");
  const hero = page.getByRole("region", { name: "精选" });
  await hero.getByRole("button", { name: /^精选 \d+：海边的夏末$/ }).click();
  await expect(hero.getByRole("heading", { level: 2 })).toHaveText("海边的夏末");
  await expect(hero.getByRole("heading", { level: 2 }).locator("img")).toHaveCount(0);
  await expect(hero.locator(".spot-slide.is-active .spot-poster")).toBeVisible();
});
