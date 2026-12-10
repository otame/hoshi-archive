import { expect, test, type APIRequestContext } from "@playwright/test";

const work = { provider: "tmdb", kind: "tv", source_id: "900001" };
const keys = Array.from(
  { length: 12 },
  (_, i) => "S01E" + String(i + 1).padStart(2, "0"),
);

async function createOrder(request: APIRequestContext, policy: Record<string, boolean>) {
  const reply = await request.post("/api/collections", {
    data: { work_ref: work, keys, policy },
  });
  expect(reply.ok()).toBe(true);
  return (await reply.json()).id as string;
}

test("轮询失败时保留页面内容，响应慢于轮询间隔也能显示", async ({
  page,
  request,
}) => {
  const id = await createOrder(request, { text_only: true });
  try {
    let mode: "slow" | "normal" | "offline" = "slow";
    await page.route("**/api/collections/" + id, async (route) => {
      if (mode === "offline") return route.abort();
      if (mode === "slow") await new Promise((done) => setTimeout(done, 4000));
      await route.continue().catch(() => {});
    });
    await page.goto("/#/collections/" + id);
    await expect(page.getByRole("heading", { name: "星轨档案" })).toBeVisible({
      timeout: 15000,
    });
    mode = "normal";
    await page.getByText("修正文件与目标集的对应").click();
    const input = page.getByLabel("下载文件相对路径");
    await input.fill("尚未保存的输入.mkv");
    mode = "offline";
    await expect(page.getByText(/Failed to fetch/)).toBeVisible();
    await page.waitForTimeout(3500);
    await expect(page.getByRole("heading", { name: "星轨档案" })).toBeVisible();
    await expect(input).toHaveValue("尚未保存的输入.mkv");
    mode = "normal";
    await expect(page.getByText(/Failed to fetch/)).toHaveCount(0);
  } finally {
    await request.delete("/api/collections/" + id).catch(() => {});
  }
});

test("停止跟踪后可以恢复", async ({ page, request }) => {
  const id = await createOrder(request, { strict_simplified: true });
  try {
    await page.goto("/#/collections/" + id);
    await page.getByRole("button", { name: "记录", exact: true }).click();
    await page.getByRole("button", { name: "停止跟踪", exact: true }).click();
    await page.getByRole("button", { name: "确认停止", exact: true }).click();
    const resume = page.getByRole("button", { name: "恢复跟踪", exact: true });
    await expect(resume).toBeVisible();
    await resume.click();
    await expect(resume).toHaveCount(0);
    const order = await (await request.get("/api/collections/" + id)).json();
    expect(order.cancelled).toBe(false);
    await expect(
      page.getByRole("button", { name: "暂停", exact: true }),
    ).toBeVisible();
  } finally {
    await request.delete("/api/collections/" + id).catch(() => {});
  }
});

test("设置页提供字体目录，探测程序不可在网页更改", async ({ page }) => {
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "目录与入库", exact: true }).click();
  await expect(page.getByLabel("字体目录", { exact: true })).toHaveValue(/Fonts$/);
  await expect(page.getByText("ffprobe 可执行文件")).toHaveCount(0);
});
