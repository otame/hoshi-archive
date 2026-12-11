import { expect, test, type Page, type Request } from "@playwright/test";

// 订阅、片库、日志、设置按页面分包。应用更新后，开着的旧页面再去要旧版本的分包会得到 404。
const chunk = (name: string) => "**/assets/" + name + "-*.js";
const isChunk = (request: Request, name = "Tracking|collections|Activity|Settings") =>
  new RegExp("/assets/(" + name + ")-[\\w-]+\\.js$").test(request.url());

function countDocuments(page: Page) {
  const loads = { count: 0 };
  page.on("request", (request) => {
    if (request.resourceType() === "document" && request.frame() === page.mainFrame())
      loads.count++;
  });
  return loads;
}

const reloadMark = (page: Page) =>
  page.evaluate(() => sessionStorage.getItem("hoshi:chunk-reload"));

test("首页空闲时预加载分包页面，标签页在后台时不下载", async ({ page }) => {
  // 先以后台标签页打开，切回前台后才开始预加载。
  await page.addInitScript(() => {
    let hidden = true;
    Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => (hidden ? "hidden" : "visible"),
    });
    (window as unknown as { __show: () => void }).__show = () => {
      hidden = false;
      document.dispatchEvent(new Event("visibilitychange"));
    };
  });
  const requested = new Set<string>();
  page.on("request", (request) => {
    if (isChunk(request)) requested.add(request.url());
  });
  await page.goto("/#/wall");
  await expect(page.getByRole("button", { name: "上一季" })).toBeVisible();
  await page.waitForTimeout(2500);
  expect([...requested]).toEqual([]);
  await page.evaluate(() => (window as unknown as { __show: () => void }).__show());
  await expect.poll(() => requested.size, { timeout: 15000 }).toBe(4);
  // 预加载过的页面打开时不再下载。
  await page.getByRole("link", { name: "日志", exact: true }).click();
  await expect(page.getByRole("group", { name: "按类别筛选" })).toBeVisible();
  expect(requested.size).toBe(4);
});

test("分包下载慢时显示与页面一致的读取占位，外壳不动", async ({ page }) => {
  let release = () => {};
  const held = new Promise<void>((done) => (release = done));
  await page.route(chunk("Activity"), async (route) => {
    await held;
    await route.continue();
  });
  await page.goto("/#/activity");
  const main = page.locator("#main-content");
  await expect(main.getByRole("heading", { name: "活动日志", level: 1 })).toBeVisible();
  await expect(main.locator(".notice")).toHaveText("正在读取…");
  await expect(
    page.getByRole("link", { name: "日志", exact: true }),
  ).toHaveAttribute("aria-current", "page");
  release();
  await expect(main.getByRole("group", { name: "按类别筛选" })).toBeVisible();
  await expect(main.getByRole("heading", { name: "活动日志", level: 1 })).toHaveCount(1);
});

test("分包已经不在时自动刷新一次，换成新版本后继续打开页面", async ({ page }) => {
  const documents = countDocuments(page);
  // 只有第一个页面（更新前打开的旧页面）拿不到分包；刷新后的页面一切正常。
  await page.route(chunk("Settings"), (route) =>
    documents.count <= 1 ? route.fulfill({ status: 404, body: "" }) : route.continue(),
  );
  const prefetched = page.waitForRequest((request) => isChunk(request, "Settings"));
  await page.goto("/#/wall");
  await expect(page.getByRole("button", { name: "上一季" })).toBeVisible();
  // 首页空闲时预加载失败，不打扰正在看的首页。
  await prefetched;
  await page.waitForTimeout(800);
  expect(documents.count).toBe(1);
  await expect(page.getByText("页面已更新")).toHaveCount(0);
  await page
    .getByRole("complementary", { name: "应用导航" })
    .getByRole("link", { name: "设置", exact: true })
    .click();
  await expect(page.getByRole("navigation", { name: "设置分类" })).toBeVisible();
  expect(documents.count).toBe(2);
  expect(page.url()).toMatch(/#\/settings$/);
  expect(await reloadMark(page)).toBeNull();
});

test("刷新后分包仍然加载失败时提示刷新，不会反复刷新", async ({ page }) => {
  const documents = countDocuments(page);
  await page.route(chunk("Activity"), (route) => route.fulfill({ status: 404, body: "" }));
  await page.goto("/#/activity");
  const notice = page.getByText("页面已更新，请刷新后继续。");
  await expect(notice).toBeVisible();
  await page.waitForTimeout(1500);
  expect(documents.count).toBe(2);
  await expect(notice).toBeVisible();

  await page.unroute(chunk("Activity"));
  await page.getByRole("button", { name: "刷新页面", exact: true }).click();
  await expect(page.getByRole("group", { name: "按类别筛选" })).toBeVisible();
  expect(documents.count).toBe(3);
  expect(await reloadMark(page)).toBeNull();
});

// 地址栏里的路由名是任意文本：与 constructor、__proto__ 这类对象自带属性同名时，也只当作未知路由。
test("路由名与对象内置属性同名时照常显示首页", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  for (const name of ["constructor", "__proto__", "toString", "hasOwnProperty", "valueOf"]) {
    await page.goto("/#/" + name);
    await expect(page.getByRole("navigation", { name: "主导航" })).toBeVisible();
    await expect(page.getByRole("button", { name: "上一季" })).toBeVisible();
  }
  expect(errors).toEqual([]);
});

// 代码还没到时的占位标题与页面自己的标题在同一位置：桌面与手机宽度都不跳。
for (const [route, chunkName, title] of [
  ["tracking", "Tracking", "订阅"],
  ["collections", "collections", "片库"],
  ["activity", "Activity", "活动日志"],
  ["settings", "Settings", "设置"],
] as const) {
  for (const width of [390, 1440]) {
    test(`${title}页代码到达前后标题位置不变（${width}px）`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      let release = () => {};
      const held = new Promise<void>((done) => (release = done));
      await page.route(chunk(chunkName), async (route) => {
        await held;
        await route.continue();
      });
      await page.goto("/#/" + route);
      const heading = page.locator("#main-content").getByRole("heading", { name: title, level: 1 });
      await expect(heading).toBeVisible();
      // 首次打开时外壳和页面有入场动画（.workspace-content 上滑），等它放完再量，
      // 不然量到的是动画途中的位置（CI 上较慢，两次都会落在动画里）。
      await heading.evaluate((h) =>
        Promise.all(
          document
            .getAnimations()
            .filter((a) => {
              const target = (a.effect as KeyframeEffect | null)?.target;
              return (
                a.playState === "running" &&
                a.effect?.getComputedTiming().endTime !== Infinity &&
                target instanceof Element &&
                target.contains(h)
              );
            })
            .map((a) => a.finished.catch(() => undefined)),
        ),
      );
      const placeholder = await heading.elementHandle();
      const before = (await heading.boundingBox())!;
      release();
      // 占位卸下、页面自己的标题出现的那一刻再量（换上的那一帧标题可能还没排好版）。
      await page.waitForFunction((h) => !h!.isConnected, placeholder);
      await expect(heading).toBeVisible();
      const after = (await heading.boundingBox())!;
      expect(Math.abs(after.y - before.y)).toBeLessThan(1);
      expect(Math.abs(after.x - before.x)).toBeLessThan(1);
    });
  }
}
