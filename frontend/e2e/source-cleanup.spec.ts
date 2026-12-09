import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

async function orderWithDownload(
  request: APIRequestContext,
  work: Record<string, string>,
  keys: string[],
  policy: Record<string, boolean>,
  type: string,
) {
  const created = await request.post("/api/collections", {
    data: { work_ref: work, keys, policy },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const task = await created.json();
  const path = "/api/collections/" + task.id;
  const searched = await request.post(path + "/searches", {
    data: { sources: ["nyaa"] },
  });
  expect(searched.ok(), await searched.text()).toBeTruthy();
  const search = await searched.json();
  const release = search.items.find((i: { type: string }) => i.type === type);
  expect(
    (await request.post(path + "/transfers", { data: { release_id: release.id } })).ok(),
  ).toBeTruthy();
  return task.id as string;
}

function card(page: Page, id: string) {
  return page
    .locator(".download-card")
    .filter({ has: page.locator('a[href="#/collections/' + id + '"]') });
}

async function statuses(request: APIRequestContext, id: string) {
  const order = await (await request.get("/api/collections/" + id)).json();
  return order.download_progress.statuses as string[];
}

const movie = { provider: "tmdb", kind: "movie", source_id: "900002" };
const series = { provider: "tmdb", kind: "tv", source_id: "900001" };

test("片单可以预览并清理一张片单的下载源文件", async ({ page, request }) => {
  const id = await orderWithDownload(
    request,
    movie,
    ["movie"],
    { preview: true, text_only: true },
    "bdrip",
  );
  try {
    await page.goto("/#/collections");
    const row = card(page, id);
    await expect(row.getByRole("progressbar", { name: "下载进度" })).toHaveAttribute(
      "value",
      "100",
    );
    await row.getByRole("button", { name: "清理源文件", exact: true }).click();
    const confirm = row.getByRole("group", { name: "确认清理源文件" });
    await expect(confirm).toContainText(/将从下载器移除 1 个任务并停止做种，删除其中 \d+ 个下载文件/);
    // Nothing was published in this preview-only order, so the videos are named.
    await expect(confirm).toContainText("没有入库记录");
    await confirm.getByRole("button", { name: "取消", exact: true }).click();
    await expect(confirm).toHaveCount(0);
    expect(await statuses(request, id)).not.toContain("retired");

    await row.getByRole("button", { name: "清理源文件", exact: true }).click();
    await confirm.getByRole("button", { name: "确认清理", exact: true }).click();
    await expect(row.getByText(/已清理 \d+ 个下载源文件/)).toBeVisible();
    await expect(row.getByRole("button", { name: "清理源文件", exact: true })).toHaveCount(0);
    expect(await statuses(request, id)).toEqual(["retired"]);
  } finally {
    await request.delete("/api/collections/" + id).catch(() => {});
  }
});

test("多选几张片单后一起清理源文件", async ({ page, request }) => {
  const first = await orderWithDownload(
    request,
    movie,
    ["movie"],
    { preview: true, strict_simplified: true },
    "web",
  );
  const second = await orderWithDownload(
    request,
    series,
    Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0")),
    { preview: true, text_only: true, strict_simplified: true },
    // Other specs leave orders on this season's BDRip; sharing it would (rightly) block cleanup.
    "web",
  );
  try {
    await page.goto("/#/collections");
    for (const id of [first, second]) {
      await expect(
        card(page, id).getByRole("progressbar", { name: "下载进度" }),
      ).toHaveAttribute("value", "100");
    }
    await page.getByRole("button", { name: "多选清理", exact: true }).click();
    const bar = page.getByRole("region", { name: "多选清理" });
    await expect(bar).toContainText("已选 0 个片单");
    await expect(bar.getByRole("button", { name: "清理源文件" })).toBeDisabled();
    await card(page, first).getByRole("checkbox").check();
    await card(page, second).getByRole("checkbox").check();
    await expect(bar).toContainText("已选 2 个片单");
    await bar.getByRole("button", { name: "清理源文件" }).click();
    const confirm = bar.getByRole("group", { name: "确认清理源文件" });
    await expect(confirm).toContainText("清理 2 个片单的下载源文件？");
    await expect(confirm).toContainText("将从下载器移除 2 个任务");
    await confirm.getByRole("button", { name: "确认清理", exact: true }).click();
    await expect(page.getByRole("status").filter({ hasText: /已清理 \d+ 个下载源文件/ })).toBeVisible();
    await expect(bar).toHaveCount(0);
    await expect(page.getByRole("button", { name: "多选清理", exact: true })).toBeVisible();
    expect(await statuses(request, first)).toEqual(["retired"]);
    expect(await statuses(request, second)).toEqual(["retired"]);
  } finally {
    for (const id of [first, second]) {
      await request.delete("/api/collections/" + id).catch(() => {});
    }
  }
});

test("还在下载的片单不提供清理源文件", async ({ page }) => {
  const order = (id: string, title: string, progress: Record<string, unknown>) => ({
    id,
    created: "2026-10-01T00:00:00Z",
    updated: "2026-10-01T00:00:00Z",
    library_root: "/tv",
    failure: null,
    state: "active",
    control_note: "",
    cancelled: false,
    kind: "archive",
    lifecycle: "collecting",
    order: "aired",
    work: { provider: "tmdb", kind: "tv", source_id: id, title, original_title: title, year: "2026" },
    targets: [{ key: "S01E01", season: 1, episode: 1, title: "Ep 1" }],
    policy: {},
    decisions: {},
    report: { complete: false, rows: [], issues: [] },
    progress: { total: 12, downloaded: 0, subtitled: 0, published: 0, waived: 0 },
    download_progress: { count: 1, known: 1, completed_bytes: 40, total_bytes: 100, ...progress },
    subscription: null,
    source_tier: null,
  });
  await page.route("**/api/collections", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: {
        items: [
          order("busy", "正在下载的整季", {
            fraction: 0.4,
            finished: 0,
            statuses: ["downloading"],
          }),
          order("done", "已经下完的整季", {
            completed_bytes: 100,
            fraction: 1,
            finished: 1,
            statuses: ["ready"],
          }),
        ],
      },
    });
  });
  await page.goto("/#/collections");
  const busy = card(page, "busy");
  const done = card(page, "done");
  await expect(done.getByRole("button", { name: "清理源文件", exact: true })).toBeVisible();
  await expect(busy.getByRole("button", { name: "暂停", exact: true })).toBeVisible();
  await expect(busy.getByRole("button", { name: "清理源文件", exact: true })).toHaveCount(0);

  await page.getByRole("button", { name: "多选清理", exact: true }).click();
  await expect(busy.getByRole("checkbox")).toBeDisabled();
  const bar = page.getByRole("region", { name: "多选清理" });
  await bar.getByRole("button", { name: "全选" }).click();
  await expect(bar).toContainText("已选 1 个片单");
  await expect(done.getByRole("checkbox")).toBeChecked();
});
