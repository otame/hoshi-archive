import { expect, test } from "./fixtures";

const PIXEL = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
  "base64",
);
// 虚构条目里只有「群青列车」带标题 Logo 和横幅（frontend/public/art 里的本地图片），
// 其余条目没有，主视觉退回海报和文字标题。
const TRAIN = "900023";
const LOGO = /^\/art\/title-zh\.svg$/;
const WIDE = /^\/art\/backdrop-1\.svg$/;

// 虚构的当季番在 2026 年 10 月开播，放送表只列最近一年开播的。把这台后端的时钟拨到那年秋天，
// 首页的精选和片架一年到头都是同一批；海报墙默认停在哪一季由浏览器的日期决定，一并固定。
test.beforeEach(async ({ page, request }) => {
  const autumn = new Date("2026-11-07T12:00:00+08:00");
  await page.clock.setFixedTime(autumn);
  await request.post("/api/demo/tracking/advance", { data: { action: "reset_clock" } });
  const moved = await request.post("/api/demo/tracking/advance", {
    data: { action: "advance_clock", seconds: (autumn.getTime() - Date.now()) / 1000 },
  });
  expect(moved.ok()).toBe(true);
});

test.describe("带主视觉的作品：标题 Logo 和横幅", () => {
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
    // 带横幅的排在最前面。
    await expect(slides.first()).toHaveAccessibleName("精选 1：群青列车");
    await hero.getByRole("button", { name: /^精选 \d+：群青列车$/ }).click();
    // 标题以 Logo 呈现，读屏和测试仍能读到作品名。
    const title = hero.getByRole("heading", { level: 2, name: "群青列车" });
    await expect(title).toBeVisible();
    await expect(title.locator("img")).toHaveAttribute("src", LOGO);
    await expect(hero.locator(".spot-slide.is-active .spot-wide")).toHaveAttribute("src", WIDE);
    // 这里不播放：还没收的作品，主按钮就是去收它。
    // 按钮已经说明没收，评分、年份那一行不再贴状态，标题上方也没有「当季在播」标签。
    await expect(hero.locator(".spot-facts")).toBeVisible();
    await expect(hero.locator(".spot-standing")).toHaveCount(0);
    await expect(hero.getByText("当季在播", { exact: true })).toHaveCount(0);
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

    // 主视觉里不再有「浏览本季新番」；海报墙原有的操作都还在下面。
    await expect(hero.getByRole("link", { name: "浏览本季新番" })).toHaveCount(0);
    await page.getByRole("button", { name: "上一季" }).scrollIntoViewIfNeeded();
    await expect(page.getByRole("button", { name: "上一季" })).toBeInViewport();
    await expect(page.locator(".wall-posters .poster").first()).toBeVisible();

    // 主视觉里的作品点进去，落在它匹配到的 TMDB 作品页。
    await page.goto("/#/wall");
    await hero.getByRole("button", { name: /^精选 \d+：群青列车$/ }).click();
    await hero.getByRole("link", { name: "订阅追更" }).click();
    await expect(page).toHaveURL(new RegExp(`#/work/tmdb/tv/${TRAIN}\\?subject=\\d+`));
    await expect(page.getByRole("heading", { level: 1, name: "群青列车" })).toBeVisible();
  });

  test("切回首页时，深浅色横幅的底边都不会闪出原图", async ({ page }) => {
    // 用高反差的纯色图暴露漏出的单行像素，不依赖横幅本身的颜色。
    await page.route("**/art/backdrop-*.svg", (route) =>
      route.fulfill({
        contentType: "image/svg+xml",
        body:
          '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="9">' +
          '<rect width="16" height="9" fill="#f0f"/></svg>',
      }),
    );
    await page.goto("/#/settings");
    // 停在页面还带小数像素位移的一帧，横幅自身的缩放继续播放。
    await page.addStyleTag({
      content: ".workspace-content { animation-play-state: paused; animation-delay: -400ms; }",
    });
    await page.getByRole("link", { name: "首页", exact: true }).click();
    const hero = page.getByRole("region", { name: "精选" });
    const wide = hero.locator(".spot-slide.is-active .spot-wide.is-loaded");
    await expect(wide).toHaveCSS("opacity", "1");

    for (const colorScheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme });
      const box = (await hero.boundingBox())!;
      const strip = await page.screenshot({
        clip: {
          x: Math.floor(box.width * 0.8),
          y: Math.floor(box.y + box.height) - 3,
          width: 1,
          height: 7,
        },
      });
      // 跨过横幅底边取样，每一行都应接近最后一行的页面底色。
      const maxDelta = await page.evaluate(async (png) => {
        const img = new Image();
        img.src = "data:image/png;base64," + png;
        await img.decode();
        const ctx = document.createElement("canvas").getContext("2d")!;
        ctx.drawImage(img, 0, 0);
        const pixels = ctx.getImageData(0, 0, 1, img.height).data;
        const background = pixels.slice(-4);
        return Math.max(...Array.from(pixels, (v, i) => Math.abs(v - background[i % 4])));
      }, strip.toString("base64"));
      expect.soft(maxDelta, colorScheme).toBeLessThan(15);
    }
  });

  test("片架和海报墙左右留白一致，按住鼠标可以左右拖动，不显示滚动条", async ({ page }) => {
    // 虚构的口碑榜只有 7 部，再拖一张卡片就到头了。补满 10 部，才有距离拖动、看中途的吸附。
    await page.route("**/api/spotlight", async (route) => {
      const reply = await route.fetch();
      const data = await reply.json();
      const shelf = data.shelves.find((one: { style: string }) => one.style === "ranked");
      const more = shelf.items.slice(0, 10 - shelf.items.length);
      shelf.items.push(...more.map((item: { key: string }) => ({ ...item, key: item.key + ":again" })));
      await route.fulfill({ response: reply, json: data });
    });
    await page.goto("/#/wall");
    const chart = page.getByRole("region", { name: "本季口碑榜" });
    await expect(chart).toBeVisible();
    await expect(chart.locator(".shelf-card")).toHaveCount(10);
    await expect(page.locator(".wall-posters")).toBeVisible();
    // 片架（标题和滑动区）与下面的海报墙左右对齐，卡片不会露到两侧留白里；主视觉仍然通栏。
    const edges = await page.evaluate(() => {
      const box = (el: Element) => {
        const b = el.getBoundingClientRect();
        return [Math.round(b.left), Math.round(b.right)];
      };
      return {
        wall: box(document.querySelector(".wall-view")!),
        rows: [...document.querySelectorAll(".shelf-row")].map(box),
        heads: [...document.querySelectorAll(".shelf-head")].map(box),
        hero: box(document.querySelector(".spotlight")!),
      };
    });
    for (const edge of [...edges.rows, ...edges.heads]) expect(edge).toEqual(edges.wall);
    expect(edges.hero).toEqual([0, page.viewportSize()!.width]);

    const row = chart.locator(".shelf-row");
    // 不显示滚动条。
    expect(await row.evaluate((e) => e.offsetHeight - e.clientHeight)).toBe(0);
    expect(await row.evaluate((e) => e.scrollWidth > e.clientWidth)).toBe(true);

    // 按住鼠标往左拖，片架跟着走；拖完松手不会点进作品。
    await row.scrollIntoViewIfNeeded();
    const box = (await row.boundingBox())!;
    const y = box.y + box.height / 2;
    const url = page.url();
    const x = box.x + box.width * 0.7;
    await page.mouse.move(x, y);
    await page.mouse.down();
    // 同样拖动 400px，分小步移动，避免惯性直接甩到最右端而测不到中途吸附。
    await page.mouse.move(x - 400, y, { steps: 40 });
    await expect(row).toHaveClass(/is-dragging/);
    expect(await row.evaluate((e) => e.scrollLeft)).toBeGreaterThan(200);
    await page.mouse.up();
    // 松手后平滑停在某张卡片的左边，吸附恢复。
    await expect(row).not.toHaveClass(/is-dragging|is-gliding/);
    const stopped = await row.evaluate((e) => {
      const origin = e.getBoundingClientRect().left;
      return [...e.children].some((card) => Math.abs(card.getBoundingClientRect().left - origin) < 1.5);
    });
    expect(stopped).toBe(true);
    expect(await row.evaluate((e) => e.scrollLeft)).toBeGreaterThan(100);
    expect(page.url()).toBe(url);

    // 不拖、直接点，照常进作品页。
    await row.locator(".shelf-card").nth(4).click();
    await expect(page).not.toHaveURL(url);
  });

  test("历年的海报墙和搜索都是虚构条目", async ({ page }) => {
    const wall = await page.request.get("/api/discovery?year=2023&types=TV,Movie,OVA,WEB");
    const titles = (await wall.json()).items.map((item: { title: string }) => item.title);
    expect(titles).toContain("星轨档案");
    expect(titles).toContain("轨道来信");
    const found = await page.request.get("/api/works?provider=tmdb&q=hoshi kiroku movie");
    expect((await found.json()).items[0]).toMatchObject({ title: "星轨档案 剧场版", kind: "movie" });
    // 测试环境里没有真实作品。
    for (const real of ["promare", "斩服少女"]) {
      const none = await page.request.get("/api/works?provider=tmdb&q=" + encodeURIComponent(real));
      expect((await none.json()).items).toHaveLength(0);
    }
  });

  test("作品页显示标题 Logo，可在「标题样式」里改选、上传、改回文字", async ({ page }) => {
    await page.goto(`/#/work/tmdb/tv/${TRAIN}`);
    const banner = page.getByRole("region", { name: "主视觉" });
    const heading = page.getByRole("heading", { level: 1, name: "群青列车" });
    await expect(heading).toBeVisible();
    const logo = banner.locator("h1 img");
    await expect(logo).toHaveAttribute("src", LOGO);
    const chinese = await logo.getAttribute("src");
    // 和首页精选一样通栏、顶到页面最上方，简介和年份都在画面里。
    await expect(banner.locator(".spot-wide").first()).toHaveAttribute("src", WIDE);
    expect((await banner.boundingBox())!.width).toBe(page.viewportSize()!.width);
    expect((await banner.boundingBox())!.y).toBeLessThanOrEqual(1);
    await expect(banner.locator(".spot-facts")).toContainText("TMDB " + TRAIN);

    // 「标题样式」和核对匹配等次要操作一起收在主视觉角落的「更多」菜单里。
    await banner.getByLabel("更多操作").click();
    await banner.getByRole("button", { name: "标题样式" }).click();
    const dialog = page.getByRole("dialog", { name: "标题样式" });
    await expect(dialog.getByRole("button", { name: "自动选择", exact: true })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await expect(dialog.getByRole("button", { name: "Logo 1（中文）" })).toBeVisible();
    try {
      await dialog.getByRole("button", { name: "Logo 2（日文）" }).click();
      await expect(logo).toHaveAttribute("src", "/art/title-ja.svg");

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
      await expect(banner.locator("h1")).toHaveText("群青列车");

      await dialog.getByLabel(" Logo 图片地址").fill("http://example.com/logo.png");
      await dialog.getByRole("button", { name: "使用" }).first().click();
      await expect(dialog.getByText("标题 Logo 需要 https 图片地址或已上传的图片")).toBeVisible();
    } finally {
      // 这台后端在各用例间共用，把这部作品恢复为自动。
      await dialog.getByRole("button", { name: "自动选择", exact: true }).click();
      await expect(logo).toHaveAttribute("src", chinese!);
    }
    await dialog.getByRole("button", { name: "完成" }).click();
    await expect(dialog).toBeHidden();
    await expect(heading).toBeVisible();
  });

  test("没有横幅的作品，主视觉退回海报；没有 Logo 的用文字标题", async ({ page }) => {
    const art = `**/api/works/tmdb/tv/${TRAIN}/artwork`;
    await page.route(art, async (route) => {
      const found = await (await route.fetch()).json();
      await route.fulfill({ json: { ...found, backdrop: null, backdrop_full: null } });
    });
    await page.goto(`/#/work/tmdb/tv/${TRAIN}`);
    const banner = page.getByRole("region", { name: "主视觉" });
    await expect(banner.locator(".spot-poster")).toBeVisible();
    await expect(banner.locator(".spot-wide")).toHaveCount(0);
    await expect(banner.locator("h1 img")).toHaveAttribute("src", LOGO);

    await page.unroute(art);
    await page.route(art, (route) =>
      route.fulfill({
        json: { logo: null, logo_mode: "auto", backdrop: null, backdrop_full: null, backdrop_custom: false },
      }),
    );
    await page.reload();
    await expect(banner.getByRole("heading", { level: 1, name: "群青列车" })).toBeVisible();
    await expect(banner.locator("h1 img")).toHaveCount(0);
    await expect(banner.locator(".spot-poster")).toBeVisible();
    await banner.getByLabel("更多操作").click();
    await expect(banner.getByRole("button", { name: "标题样式" })).toBeVisible();
  });

  test("从首页点进作品页，主视觉一次到位：不跳动、不闪烁", async ({ page }) => {
    // 季集故意慢一点回来，好看清等待时画面是否稳住。
    await page.route("**/api/works/tmdb/tv/*/episodes**", async (route) => {
      await new Promise((resolve) => setTimeout(resolve, 700));
      await route.continue();
    });
    await page.goto("/#/wall");
    const hero = page.getByRole("region", { name: "精选" });
    await hero.getByRole("button", { name: /^精选 \d+：群青列车$/ }).click();
    await page.evaluate(() => {
      const seen: { main: string; height: number; shown: boolean; title: string; text: string }[] = [];
      (window as unknown as { __frames: typeof seen }).__frames = seen;
      let mains = 0;
      const tick = () => {
        const main = document.querySelector("main") as HTMLElement | null;
        const banner = document.querySelector(".work-spotlight");
        if (main && banner) {
          main.dataset.probe ||= String(++mains);
          seen.push({
            main: main.dataset.probe,
            height: Math.round(banner.getBoundingClientRect().height),
            shown: banner.classList.contains("is-shown"),
            title: banner.querySelector("h1")?.textContent || "",
            text: main.textContent || "",
          });
        }
        if (seen.length < 4000) requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    });
    await hero.getByRole("link", { name: "订阅追更" }).click();
    await expect(page).toHaveURL(new RegExp(`#/work/tmdb/tv/${TRAIN}\\?subject=\\d+`));
    await expect(page.getByRole("heading", { level: 1, name: "群青列车" })).toBeVisible();
    await expect(page.getByLabel("下载季")).toBeVisible();
    await page.waitForTimeout(300);
    const frames: { main: string; height: number; shown: boolean; title: string; text: string }[] =
      await page.evaluate(() => (window as unknown as { __frames: never }).__frames);
    expect(frames.length).toBeGreaterThan(10);
    // 条目页认出作品后原地换成作品页：同一个页面容器，入场动画不重播。
    expect(new Set(frames.map((f) => f.main)).size).toBe(1);
    // 主视觉从第一帧起就是最终的高度。
    expect(new Set(frames.map((f) => f.height)).size).toBe(1);
    // 只亮一次，亮了不收回；标题从头到尾只出现过这一个。
    const firstShown = frames.findIndex((f) => f.shown);
    expect(firstShown).toBeGreaterThan(0);
    expect(frames.slice(firstShown).every((f) => f.shown)).toBe(true);
    expect(new Set(frames.map((f) => f.title).filter(Boolean))).toEqual(new Set(["群青列车"]));
    // 中间不再闪过条目页、「作品详情」占位或「正在读取季集」之类的半成品。
    for (const frame of frames) {
      expect(frame.text).not.toContain("正在匹配作品");
      expect(frame.text).not.toContain("正在读取季集");
      expect(frame.text).not.toContain("作品详情");
    }
  });

  test("再打开首页先画出上次的精选和片架，新结果到了原地换上，海报墙不挪位置", async ({ page }) => {
    let hold = 0;
    await page.route("**/api/spotlight", async (route) => {
      await new Promise((resolve) => setTimeout(resolve, hold));
      await route.continue();
    });
    await page.goto("/#/wall");
    const hero = page.getByRole("region", { name: "精选" });
    await expect(page.getByRole("region", { name: "本季口碑榜" })).toBeVisible();
    await page.addInitScript(() => {
      const tops: number[] = [];
      (window as unknown as { __wallTops: number[] }).__wallTops = tops;
      const tick = () => {
        const wall = document.querySelector(".wall-view");
        if (wall) tops.push(Math.round(wall.getBoundingClientRect().top + scrollY));
        if (tops.length < 4000) requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    });
    // 精选故意晚回来：等它的这段时间里，画面要已经是上次的样子。
    hold = 2500;
    let answered = page.waitForResponse("**/api/spotlight");
    await page.reload();
    await expect(hero).toBeVisible({ timeout: 1500 });
    await expect(page.locator(".spotlight.is-waiting")).toHaveCount(0);
    await answered;
    await page.waitForTimeout(300);
    const tops: number[] = await page.evaluate(
      () => (window as unknown as { __wallTops: number[] }).__wallTops,
    );
    expect(tops.length).toBeGreaterThan(10);
    // 只有入场动画那几像素的位移，没有被主视觉和片架一下推到下面去。
    expect(Math.max(...tops) - Math.min(...tops)).toBeLessThanOrEqual(24);

    // 本机还没存过（第一次打开）：主视觉和片架先按卡片的尺寸占位。
    await page.evaluate(() => localStorage.removeItem("hoshi:spotlight"));
    answered = page.waitForResponse("**/api/spotlight");
    await page.reload();
    await expect(page.locator(".spotlight.is-waiting")).toBeVisible();
    expect(await page.locator(".shelves.is-waiting .shelf").count()).toBeGreaterThan(0);
    await answered;
    await expect(hero).toBeVisible();
    await expect(page.locator(".shelves.is-waiting")).toHaveCount(0);
  });

  test("Plex 就绪的作品在片名后面跟一个 Plex 配色的标记，不再写绿色的「Plex 就绪」", async ({ page }) => {
    // 把精选里的第一部、每条片架里的第一部改成「12 集都在 Plex 里、已看完」。
    const ready = {
      state: "ready",
      total: 12,
      ready: 12,
      settled: 12,
      done: true,
      plex: "listed",
      watch: { state: "watched", watched: 12, available: 12, next: null, last_viewed: 0 },
    };
    await page.route("**/api/spotlight", async (route) => {
      const reply = await route.fetch();
      const data = await reply.json();
      data.hero[0].status = ready;
      for (const shelf of data.shelves) shelf.items[0].status = ready;
      await route.fulfill({ response: reply, json: data });
    });
    await page.goto("/#/wall");
    const hero = page.getByRole("region", { name: "精选" });
    // 主视觉：就绪标记加一句话，和评分、年份排在一行，没有胶囊底色。
    const said = hero.locator(".spot-facts .spot-standing");
    await expect(said).toHaveText("Plex 就绪 · 12 集 · 已看完");
    await expect(said.locator(".ready-badge.is-plex")).toBeVisible();
    expect(await said.evaluate((e) => getComputedStyle(e).backgroundColor)).toBe("rgba(0, 0, 0, 0)");

    // 片架：标记紧跟片名，海报上不再压一枚「Plex 就绪」角标；鼠标停上去能看到细节。
    const cards = page.locator(".shelf-card", { has: page.locator(".ready-badge") });
    await expect(cards.first()).toBeVisible();
    for (const card of await cards.all()) {
      await expect(card.locator(".poster-flag")).toHaveCount(0);
      // 金色圆标、深色箭头：用的是 Plex 自己的颜色。
      expect(
        await card.locator(".ready-badge.is-plex .ready-badge-disc").evaluate((e) => getComputedStyle(e).fill),
      ).toBe("rgb(229, 160, 13)");
      await expect(card.locator(".poster-tile-name").getByRole("img")).toHaveAccessibleName(
        "Plex 就绪 12/12 · 已看完",
      );
      const badge = (await card.locator(".ready-badge").boundingBox())!;
      const title = (await card.locator(".poster-tile-title").boundingBox())!;
      const whole = (await card.boundingBox())!;
      // 片名放不下时省略的是片名，标记仍在卡片里面。
      expect(badge.x).toBeGreaterThanOrEqual(title.x + title.width);
      expect(badge.x + badge.width).toBeLessThanOrEqual(whole.x + whole.width + 0.5);
    }
    await expect(page.getByText(/^Plex 就绪 12\/12/)).toHaveCount(0);
  });

  test("片架上已经有片单的作品点进去直接到片单，进度写在海报底部；还没收的照常进条目页", async ({ page }) => {
    // 口碑榜的第一部改成「这一季有片单、追到第 3 集」，第二部保持没收过。
    const owned = "0123456789abcdef0123456789abcdef";
    let plain = "";
    await page.route("**/api/spotlight", async (route) => {
      const reply = await route.fetch();
      const data = await reply.json();
      const shelf = data.shelves.find((one: { style: string }) => one.style === "ranked");
      shelf.items[0].status = {
        state: "progress",
        collection_id: owned,
        airing: true,
        total: 12,
        ready: 3,
        settled: 3,
        plex: "listed",
      };
      shelf.items[1].status = { state: "new", collection_id: null };
      plain = shelf.items[1].href;
      // 第三部已经入库，Plex 还没扫到：还不算就绪。
      shelf.items[2].status = {
        state: "progress",
        collection_id: "fedcba9876543210fedcba9876543210",
        airing: false,
        picked: true,
        total: 12,
        ready: 0,
        settled: 12,
        stages: { plex: 12 },
        plex: "unseen",
      };
      await route.fulfill({ response: reply, json: data });
    });
    await page.goto("/#/wall");
    const cards = page.getByRole("region", { name: "本季口碑榜" }).locator(".shelf-card");
    const card = cards.nth(0);
    await expect(card).toHaveAttribute("href", "#/collections/" + owned);
    await expect(cards.nth(1)).toHaveAttribute("href", plain);
    expect(plain).toMatch(/^#\/subjects\//);
    await expect(cards.nth(1).locator(".poster-flag, .ready-badge")).toHaveCount(0);
    await expect(cards.nth(2).locator(".poster-flag")).toHaveText("等 Plex 扫描 12 集");
    await expect(cards.nth(2).locator(".ready-badge")).toHaveCount(0);

    // 进度：海报底部一层渐暗，白字前一个蓝色小圆点，和片库海报墙上一个样子。
    const flag = card.locator(".poster-flag");
    await expect(flag).toHaveText("追更中 3/12");
    const look = await flag.evaluate((e) => ({
      shade: getComputedStyle(e).backgroundImage,
      dot: getComputedStyle(e, "::before").backgroundColor,
    }));
    expect(look.shade).toContain("linear-gradient");
    expect(look.dot).toBe("rgb(141, 184, 255)");
    // 横贯海报、贴着底边。两个框在同一帧里量，免得入场动画还没停时量出差来。
    const [wider, lower] = await flag.evaluate((e) => {
      const art = e.parentElement!.getBoundingClientRect();
      const strip = e.getBoundingClientRect();
      return [strip.width - art.width, strip.bottom - art.bottom];
    });
    expect(Math.abs(wider)).toBeLessThan(1);
    expect(Math.abs(lower)).toBeLessThan(1);

    // 停在卡片上就先去取片单；点下去到的是片单页，不是条目页。
    const warmed = page.waitForRequest("**/api/collections/" + owned);
    await card.hover();
    await warmed;
    await card.click();
    await expect(page).toHaveURL(new RegExp("#/collections/" + owned + "$"));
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
    // 手机上片架和海报墙一样留着页边，不贴屏幕边。
    const sides = await page.evaluate(() =>
      [".shelf-ranked .shelf-row", ".wall-view"].map((selector) => {
        const b = document.querySelector(selector)!.getBoundingClientRect();
        return [Math.round(b.left), Math.round(b.right)];
      }),
    );
    expect(sides[0]).toEqual(sides[1]);
    expect(sides[0][0]).toBeGreaterThan(0);
  });
});

test("没有刮削到图的作品，主视觉退回海报和文字标题", async ({ page }) => {
  // 「海边的夏末」没有 Logo 和横幅。
  await page.goto("/#/wall");
  const hero = page.getByRole("region", { name: "精选" });
  await hero.getByRole("button", { name: /^精选 \d+：海边的夏末$/ }).click();
  await expect(hero.getByRole("heading", { level: 2 })).toHaveText("海边的夏末");
  await expect(hero.getByRole("heading", { level: 2 }).locator("img")).toHaveCount(0);
  await expect(hero.locator(".spot-slide.is-active .spot-poster")).toBeVisible();
});

test("精选的文字、主按钮与海报随系统或手动配色一起切换", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
  await page.goto("/#/wall");
  const hero = page.getByRole("region", { name: "精选" });
  // 换到一部没有横幅的：下面看的是海报这种画法。减弱动效时精选不自动翻页。
  await hero.getByRole("button", { name: /^精选 \d+：海边的夏末$/ }).click();
  const poster = hero.locator(".spot-slide.is-active .spot-poster");
  const title = hero.getByRole("heading", { level: 2 });
  const primary = hero.locator(".spot-primary");
  const checkLight = async () => {
    await expect(page.locator("body")).toHaveCSS("background-color", "rgb(244, 248, 253)");
    await expect(title).toHaveCSS("color", "rgb(20, 39, 65)");
    await expect(primary).toHaveCSS("background-color", "rgb(39, 95, 196)");
    await expect(poster).toHaveCSS("border-radius", "0px");
    // 没有横幅时，海报左沿渐隐，底下保留同一张图的虚化背景。
    await expect(hero.locator(".spot-slide.is-active .spot-haze")).toBeVisible();
    await expect(poster).toHaveCSS("mask-image", /linear-gradient/);
  };
  await checkLight();
  const height = (await hero.boundingBox())!.height;
  await page.emulateMedia({ colorScheme: "dark" });
  expect((await hero.boundingBox())!.height).toBe(height);
  await expect(title).toHaveCSS("color", "rgb(255, 255, 255)");
  await expect(primary).toHaveCSS("background-color", "rgb(255, 255, 255)");
  await expect(poster).toHaveCSS("border-radius", "14px");
  await expect(poster).toHaveCSS("mask-image", "none");
  await expect(hero.locator(".spot-slide.is-active .spot-haze")).toBeVisible();

  await page.getByLabel("更多", { exact: true }).click();
  await page.getByRole("button", { name: "浅色配色" }).click();
  await checkLight();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(poster).toHaveCSS("width", "390px");
  await expect(poster).toHaveCSS("mask-image", "none");
  await expect(primary).toBeInViewport();
});
