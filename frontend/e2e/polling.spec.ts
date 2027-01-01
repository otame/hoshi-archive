import { expect, Page, Request, test } from "./fixtures";
import { order, readiness } from "./libraryFixtures";

// 模拟标签页切到后台 / 切回前台：改写 document.hidden 与 visibilityState，再发 visibilitychange。
async function setHidden(page: Page, hidden: boolean) {
  await page.evaluate((value) => {
    Object.defineProperty(document, "hidden", {
      configurable: true,
      get: () => value,
    });
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => (value ? "hidden" : "visible"),
    });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
}

// 记下页面对某个接口发出的每一次 GET。
function watchRequests(page: Page, pathname: string) {
  const seen: number[] = [];
  page.on("request", (request) => {
    if (request.method() === "GET" && new URL(request.url()).pathname === pathname)
      seen.push(Date.now());
  });
  return seen;
}

// 接管页面里的时钟。片单都停着时隔 20 秒才读一次，照真实时间等，一条用例要好几分钟。
// 页面照常读完以后 stop()：时钟跳到打开一分钟后停住——刚打开时照快间隔读的那一阵已经过去，
// 页面停了下来；之后只有 pass() 能让时间往前走，读了几次就数得准。
const opened = new Date("2026-10-01T12:00:00+08:00").getTime();
async function fakeClock(page: Page) {
  const open = new Set<Request>();
  page.on("request", (request) => {
    if (new URL(request.url()).pathname.startsWith("/api/")) open.add(request);
  });
  page.on("requestfinished", (request) => open.delete(request));
  page.on("requestfailed", (request) => open.delete(request));
  await page.clock.install({ time: opened });
  // 分小步走，每一步都等发出去的请求回来：定时读取照页面时钟排，回应却按真实时间到，
  // 一口气拨过去的话，后一次定时会撞上前一次还没回来的读取。
  const pass = async (ms: number) => {
    for (let left = ms; left > 0; left -= 500) {
      await page.clock.runFor(Math.min(500, left));
      await expect.poll(() => open.size, { intervals: [10] }).toBe(0);
    }
  };
  return {
    async stop() {
      await page.clock.pauseAt(opened + 60_000);
      // 跳过去时到点的定时读取各补了一次：等它们回来，再错开几秒，后面数的时候不踩在整点上。
      await pass(5_000);
    },
    pass,
    /** 拨到 seen 里多出一次读取为止：回来时刚读过，离下一次定时读取最远。 */
    async next(seen: number[]) {
      const had = seen.length;
      for (let spent = 0; seen.length === had; spent += 500) {
        expect(spent, "半分钟里总该再读一次").toBeLessThan(30_000);
        await pass(500);
      }
    },
  };
}

// 打开片库，等它读到第一份列表。「片库」这个标题在分包加载完之前就由占位页画出来了，
// 那时片库自己还没开始读；接管时钟要等它真的开始以后。
async function openLibrary(page: Page) {
  const listed = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/api/collections",
  );
  await page.goto("/#/collections");
  await listed;
  await expect(page.getByRole("heading", { name: "片库" }).first()).toBeVisible();
}

// 数 React 把改动落到页面上的次数，一次就是一次重画。React 启动时会向开发工具的钩子报到，
// 这里只借这个钩子数数，应用自己的代码不用为测试留口子。
async function countRedraws(page: Page) {
  await page.addInitScript(() => {
    const w = window as unknown as { redraws: number; __REACT_DEVTOOLS_GLOBAL_HOOK__: unknown };
    w.redraws = 0;
    w.__REACT_DEVTOOLS_GLOBAL_HOOK__ = {
      supportsFiber: true,
      isDisabled: false,
      renderers: new Map(),
      checkDCE() {},
      inject: () => 1,
      onCommitFiberRoot() {
        w.redraws += 1;
      },
      onPostCommitFiberRoot() {},
      onCommitFiberUnmount() {},
    };
  });
  return () => page.evaluate(() => (window as unknown as { redraws: number }).redraws);
}

test("导航预取完成或仍在路上时，打开页面不重复读取，定时轮询照常刷新", async ({ page }) => {
  const collections = watchRequests(page, "/api/collections");
  const dashboard = watchRequests(page, "/api/tracking/dashboard");
  const pending = Promise.withResolvers<void>();
  await page.route("**/api/tracking/dashboard", async route => {
    await pending.promise;
    await route.continue();
  });
  await page.clock.install();
  await page.goto("/#/wall");
  const nav = page.getByRole("navigation", { name: "主导航" });
  const library = nav.getByRole("link", { name: "片库" });
  const ready = page.waitForResponse("**/api/collections");
  await library.hover();
  await (await ready).finished();
  await library.click();
  await expect(page.getByText(/片库还是空的/)).toBeVisible();
  const poll = page.waitForResponse("**/api/collections");
  await page.clock.fastForward(3500);
  await poll;
  const tracking = nav.getByRole("link", { name: "订阅" });
  const reading = page.waitForRequest("**/api/tracking/dashboard");
  await tracking.hover();
  await reading;
  await tracking.click();
  await expect(page.getByText("正在读取订阅…")).toBeVisible();
  pending.resolve();
  await expect(page.getByText(/还没有正在追更/)).toBeVisible();
  expect(collections).toHaveLength(2);
  expect(dashboard).toHaveLength(1);
});

test("导航预取后保存设置或等待过久，打开片库和订阅重新读取", async ({ page }) => {
  const collections = watchRequests(page, "/api/collections");
  const dashboard = watchRequests(page, "/api/tracking/dashboard");
  await page.clock.install();
  await page.goto("/#/settings");
  const nav = page.getByRole("navigation", { name: "主导航" });
  const library = nav.getByRole("link", { name: "片库" });
  const ready = page.waitForResponse("**/api/collections");
  await library.hover();
  await (await ready).finished();
  await page.locator("#setting-default_provider").selectOption("tvdb");
  await page.getByRole("button", { name: "保存设置" }).click();
  await expect(page.getByText("设置已保存")).toBeVisible();
  await library.click();
  await expect.poll(() => collections.length).toBe(2);
  const tracking = nav.getByRole("link", { name: "订阅" });
  const read = page.waitForResponse("**/api/tracking/dashboard");
  await tracking.hover();
  await (await read).finished();
  await page.clock.fastForward(3000);
  await tracking.click();
  await expect.poll(() => dashboard.length).toBe(2);
});

test("标签页在后台时片库停止轮询，切回前台立刻刷新并恢复轮询", async ({ page }) => {
  const seen = watchRequests(page, "/api/collections");
  await page.goto("/#/collections");
  await expect(page.getByRole("heading", { name: "片库" }).first()).toBeVisible();
  // 首屏读一次，刚打开的这一阵每 3.5 秒一次：先确认它确实在轮询。
  await expect.poll(() => seen.length, { timeout: 10000 }).toBeGreaterThanOrEqual(2);

  await setHidden(page, true);
  // 切走那一刻还在路上的请求可能补读一次，留出余量再开始数。
  await page.waitForTimeout(1000);
  const whileHidden = seen.length;
  // 超过两个轮询间隔都不该再有请求。
  await page.waitForTimeout(8000);
  expect(seen.length).toBe(whileHidden);

  await setHidden(page, false);
  // 不等下一个 3.5 秒间隔，切回来马上补一次。
  await expect.poll(() => seen.length, { timeout: 1500 }).toBeGreaterThan(whileHidden);
  // 然后照常按间隔继续轮询。
  await expect
    .poll(() => seen.length, { timeout: 6000 })
    .toBeGreaterThan(whileHidden + 1);
});

test("海报墙更新进度在后台停止追问，切回前台立刻续上", async ({ page }) => {
  // 让更新一直处于「进行中」，页面就会每 1.2 秒追问一次进度。
  await page.route("**/api/catalog-refresh", async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({
      response,
      json: {
        ...body,
        status: "running",
        started: 1,
        year: 2026,
        completed: 0,
        total: 3,
        page_read: 0,
        page_total: 0,
      },
    });
  });
  const seen = watchRequests(page, "/api/catalog-refresh");
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "海报墙与收藏" }).click();
  await expect(page.getByText(/正在更新 2026 年/)).toBeVisible();
  const opened = seen.length;
  await expect.poll(() => seen.length).toBeGreaterThanOrEqual(opened + 2);

  await setHidden(page, true);
  await page.waitForTimeout(800);
  const whileHidden = seen.length;
  // 相当于三个多追问间隔。
  await page.waitForTimeout(4000);
  expect(seen.length).toBe(whileHidden);

  await setHidden(page, false);
  await expect.poll(() => seen.length, { timeout: 1000 }).toBeGreaterThan(whileHidden);
  await expect
    .poll(() => seen.length, { timeout: 4000 })
    .toBeGreaterThan(whileHidden + 1);
});

test("片库内容没变时不提醒读取较慢，读取迟迟没有回来才说明看到的是什么时候的状态", async ({ page }) => {
  const collected = "2026-10-01T08:30:00+08:00";
  let slow = false;
  let unchanged = 0;
  let hanging = 0;
  await page.route("**/api/collections", async (route) => {
    if (slow) {
      hanging += 1;
      return; // 一直不回应
    }
    // 片单没有变化：服务端照常很快回应，只是不带内容，也就没有新的 collected_at。
    if (route.request().headers()["if-none-match"]) {
      unchanged += 1;
      return route.fulfill({ status: 304 });
    }
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), collected_at: collected } });
  });
  const seen = watchRequests(page, "/api/collections");
  const clock = await fakeClock(page);
  await openLibrary(page);
  await clock.stop();
  const note = page.getByText(/片库读取较慢，现在显示的是 .+ 的状态/);
  // 停下来以后隔 20 秒才读一次。离上一次读到已经 15 秒、下一次还没到：
  // 每次都是 304，间隔再长也不算读取慢。
  await clock.next(seen);
  await clock.pass(15_000);
  expect(unchanged).toBe(seen.length - 1);
  await expect(note).toHaveCount(0);

  // 下一次读取发出去以后一直没有回应：等满 12 秒才提醒。
  slow = true;
  // 跳过 20 秒轮询间隔剩下的 5 秒，让读取在这一刻发出。
  // 等拦截器收到请求时停住页面时钟，避免把事件传递的延迟也算进等待时间。
  await page.clock.fastForward(5_000);
  await expect.poll(() => hanging).toBe(1);
  await page.clock.runFor(10_500);
  await expect(note).toHaveCount(0);
  await page.clock.runFor(2_000);
  await expect(note).toBeVisible();
  // 写的是最后一次读到的时间，不是内容上次变化的时间。
  const changed = await page.evaluate(
    (at) => new Date(at).toLocaleTimeString("zh-CN", { hour12: false }),
    collected,
  );
  await expect(note).not.toContainText(changed);
});

const done = order("done", "已经入库的整季", { readiness: readiness(true, "unwatched") });
const coming = order("coming", "还在下载的整季", {
  lifecycle: "collecting",
  source_tier: null,
  report: { complete: false, issues: [] },
  progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
  download_progress: {
    count: 1,
    known: 1,
    finished: 0,
    completed_bytes: 33,
    total_bytes: 100,
    fraction: 0.33,
    statuses: ["downloading"],
  },
  readiness: readiness(false, null, "downloading"),
});

test("片库里都停着时隔 20 秒才读一次，有下载在走就照旧每 3.5 秒读", async ({ page }) => {
  let shelf = [done];
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({ json: { items: shelf } });
  });
  const seen = watchRequests(page, "/api/collections");
  const clock = await fakeClock(page);
  await page.goto("/#/collections");
  await expect(page.getByText("1 部作品", { exact: true })).toBeVisible();
  await clock.stop();

  // 都停着：一分钟只读 3 次。
  let from = seen.length;
  await clock.pass(60_000);
  expect(seen.length - from).toBe(3);

  // 别处给片库加了一张正在下载的片单：下一次读到以后改回 3.5 秒，下载没完就一直这么读。
  shelf = [done, coming];
  await clock.next(seen);
  await expect(page.getByRole("region", { name: "未就绪" }).getByRole("link")).toHaveCount(1);
  from = seen.length;
  await clock.pass(60_000);
  expect(seen.length - from).toBeGreaterThanOrEqual(16);

  // 下完入库了：再盯 20 秒，然后又停下来。
  shelf = [done];
  await clock.next(seen);
  await expect(page.getByRole("region", { name: "未就绪" })).toHaveCount(0);
  await clock.pass(24_000);
  from = seen.length;
  await clock.pass(60_000);
  expect(seen.length - from).toBe(3);
});

test("停着的片库切到后台不再读取，切回前台马上读一次并重新盯上一阵", async ({ page }) => {
  const seen = watchRequests(page, "/api/collections");
  const clock = await fakeClock(page);
  await openLibrary(page);
  await clock.stop();
  // 已经停下来了：20 秒里只读一次。
  const resting = seen.length;
  await clock.pass(20_000);
  expect(seen.length - resting).toBe(1);

  await setHidden(page, true);
  const hidden = seen.length;
  await clock.pass(120_000);
  expect(seen.length).toBe(hidden);

  // 时钟没有往前走：这一次是切回来当时读的，不是等到了哪个间隔。
  await setHidden(page, false);
  await expect.poll(() => seen.length).toBe(hidden + 1);
  // 离开这么久，片库可能变了不少：回来先照 3.5 秒读几次。
  await clock.pass(11_000);
  expect(seen.length).toBe(hidden + 4);
});

const movie = { work_ref: { provider: "tvdb", kind: "movie", source_id: "810002" }, keys: ["movie"] };

test("片库没有变化时服务端答 304，页面不重画；别处有了变化照常显示出来", async ({ page, request }) => {
  const made = await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "movie", source_id: "900002" }, keys: ["movie"] },
  });
  expect(made.ok(), await made.text()).toBeTruthy();
  const paths = ["/api/collections/" + (await made.json()).id];
  const replies: number[] = [];
  page.on("response", (response) => {
    if (response.request().method() === "GET" && new URL(response.url()).pathname === "/api/collections")
      replies.push(response.status());
  });
  const seen = watchRequests(page, "/api/collections");
  const redraws = await countRedraws(page);
  const clock = await fakeClock(page);
  try {
    await page.goto("/#/collections");
    await expect(page.getByText("1 部作品", { exact: true })).toBeVisible();
    await clock.stop();
    const asked = replies.length;
    const drawn = await redraws();
    await clock.pass(60_000);
    expect(replies.slice(asked)).toEqual([304, 304, 304]);
    expect((await redraws()) - drawn).toBe(0);

    const more = await request.post("/api/collections", { data: movie });
    expect(more.ok(), await more.text()).toBeTruthy();
    paths.push("/api/collections/" + (await more.json()).id);
    await clock.next(seen);
    await expect(page.getByText("2 部作品", { exact: true })).toBeVisible();
    expect(await redraws()).toBeGreaterThan(drawn);
  } finally {
    for (const path of paths) await request.delete(path).catch(() => {});
  }
});

test("片单页读回来的内容和手上的一样时不重画，做了操作一秒后就补读一次", async ({ page, request }) => {
  const made = await request.post("/api/collections", { data: movie });
  expect(made.ok(), await made.text()).toBeTruthy();
  const path = "/api/collections/" + (await made.json()).id;
  const seen = watchRequests(page, path);
  const redraws = await countRedraws(page);
  const clock = await fakeClock(page);
  try {
    await page.goto("/#" + path.slice(4));
    await expect(page.getByRole("button", { name: "选择片源 →" })).toBeVisible();
    await clock.stop();
    // 这个接口没有 ETag，每次都把整份内容读回来：一样就当没读到新的。
    let from = seen.length;
    const drawn = await redraws();
    await clock.pass(60_000);
    expect(seen.length - from).toBe(3);
    expect((await redraws()) - drawn).toBe(0);

    // 刚读过一次，离下一次定时读取还有 20 秒：搜索片源成功以后一秒就补读，不用等那么久。
    await clock.next(seen);
    from = seen.length;
    await page.getByRole("button", { name: "选择片源 →" }).click();
    await page.getByRole("button", { name: "搜索片源", exact: true }).click();
    await expect(page.locator(".release").first()).toBeVisible();
    await clock.pass(1_500);
    expect(seen.length).toBe(from + 1);
  } finally {
    await request.delete(path).catch(() => {});
  }
});
