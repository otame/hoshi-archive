import { expect, Page, test } from "@playwright/test";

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

test("标签页在后台时片库停止轮询，切回前台立刻刷新并恢复轮询", async ({ page }) => {
  const seen = watchRequests(page, "/api/collections");
  await page.goto("/#/collections");
  await expect(page.getByRole("heading", { name: "片库" }).first()).toBeVisible();
  // 首屏读一次，之后每 3.5 秒一次：先确认它确实在轮询。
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
  await page.getByRole("button", { name: "海报墙更新" }).click();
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
