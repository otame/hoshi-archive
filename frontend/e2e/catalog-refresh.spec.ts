import { expect, test } from "./fixtures";

test("自动更新计划随底部保存栏保存，点击立即更新会发布并保留结果", async ({ page }) => {
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "海报墙与收藏" }).click();
  const days = page.getByRole("spinbutton", { name: "更新间隔（天）" });
  await expect(days).toHaveValue("7");
  await days.fill("3");
  const run = page.getByRole("button", { name: "立即更新", exact: true });
  // 间隔还没保存时先不更新，免得按旧计划跑完又排到旧的下次时间。
  await expect(run).toBeDisabled();
  const saved = page.waitForRequest(
    (r) => r.url().endsWith("/api/catalog-refresh") && r.method() === "PUT",
  );
  await page.getByRole("button", { name: "保存设置" }).click();
  expect((await saved).postDataJSON()).toEqual({ days: 3 });
  await expect(page.getByText("设置已保存")).toBeVisible();
  await run.click();
  await expect(page.getByText(/上次更新完成于/)).toBeVisible();
  await page.reload();
  await expect(days).toHaveValue("3");
  await expect(page.getByText(/上次更新完成于/)).toBeVisible();
});

test("普通页根据实际列数填满末行，最后一页只显示剩余条目", async ({ page }) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  const data = Array.from({ length: 61 }, (_, i) => ({
    subject_id: i + 1,
    title: `演示 ${i + 1}`,
    type: "TV",
    date: "2026-10-01",
    votes: 0,
  }));
  await page.route("**/api/discovery?**", async (route) => {
    const q = new URL(route.request().url()).searchParams;
    const size = Number(q.get("limit")),
      current = Number(q.get("page"));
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
  const cards = page.locator(".wall-posters .poster");
  await expect(cards.first()).toBeVisible();
  const columns = await cards
    .first()
    .evaluate(
      (el) =>
        getComputedStyle(el.parentElement!).gridTemplateColumns.split(/\s+/)
          .length,
    );
  // 筛选改为弹出面板后，1920 宽的海报区可放 8 列。
  expect(columns).toBe(8);
  const size = Math.ceil(24 / columns) * columns;
  await expect(cards).toHaveCount(size);
  const next = page.getByRole("button", { name: "下一页" });
  await next.click();
  await expect(cards.first()).toHaveAttribute("title", `演示 ${size + 1}`);
  await expect(cards).toHaveCount(size);
  await page.getByRole("button", { name: "最后一页" }).click();
  await expect(cards).toHaveCount(data.length % size);
  await expect(cards.last()).toHaveAttribute("title", "演示 61");
});
