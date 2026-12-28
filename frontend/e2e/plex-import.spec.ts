import { expect, test } from "./fixtures";
import { mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

const sample = readFileSync(
  fileURLToPath(new URL("../../backend/media/fixtures/sample.mkv", import.meta.url)),
);

test("把 Plex 里已有的一季认领进片库，文件保持原样", async ({ page, request }) => {
  const settings = await (await request.get("/api/settings")).json();
  const show = path.join(settings.tv_root, "星轨档案 (2023) {tmdb-900001}");
  const files = [1, 2].map((n) => path.join(show, "S02", `Hoshi Kiroku - S02E0${n}.mkv`));
  mkdirSync(path.dirname(files[0]), { recursive: true });
  // 两集内容各不相同：样片后面接一个长度不同的 EBML Void 元素。
  files.forEach((file, n) =>
    writeFileSync(file, Buffer.concat([sample, Buffer.from([0xec, 0x81 + n, ...Array(n + 1).fill(0)])])),
  );
  const episodes = files.map((file, n) => ({
    ratingKey: String(200 + n),
    grandparentRatingKey: "1",
    parentIndex: 2,
    index: n + 1,
    Media: [{ Part: [{ id: n + 1, exists: 1, file }] }],
  }));
  const server = createServer((req, res) => {
    const url = new URL(req.url!, "http://127.0.0.1");
    if (req.headers["x-plex-token"] !== "local-only-test") {
      res.writeHead(401).end();
      return;
    }
    const type = url.searchParams.get("type");
    const body =
      url.pathname === "/library/sections"
        ? {
            size: 1,
            Directory: [
              { type: "show", key: "1", title: "Anime", Location: [{ path: settings.tv_root }] },
            ],
          }
        : type === "2"
          ? {
              size: 1,
              Metadata: [
                { ratingKey: "1", title: "星轨档案", year: 2023, Guid: [{ id: "tmdb://900001" }] },
              ],
            }
          : { size: episodes.length, Metadata: episodes };
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ MediaContainer: body }));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    await page.goto("/#/settings");
    await page.getByRole("button", { name: "媒体服务器", exact: true }).click();
    await page
      .getByLabel("Plex 服务器地址", { exact: true })
      .fill("http://127.0.0.1:" + (server.address() as AddressInfo).port);
    await page.getByLabel("Plex 访问令牌", { exact: true }).fill("local-only-test");
    await page.getByRole("button", { name: "保存设置" }).click();
    await expect(page.getByText(/上次同步.*1 部作品.*2 集剧集/)).toBeVisible();

    const panel = page.getByRole("group", { name: "从 Plex 认领" });
    const view = panel.getByRole("button", { name: "查看可以认领的作品" });
    // 只有影响认领的字段没保存时才禁用：改 Plex 网页地址不影响，改 Plex 侧追番目录要先保存。
    await page.getByLabel("Plex 网页地址（可选）").fill("http://nas:32400");
    await expect(view).toBeEnabled();
    await page.getByLabel("Plex 侧追番目录（可选）").fill("/media/tracking");
    await expect(view).toBeDisabled();
    await expect(panel).toContainText("先保存「Plex 侧追番目录」的更改");
    await page.getByRole("button", { name: "撤销更改" }).click();
    await view.click();
    await expect(panel.getByText("已选 1 / 1")).toBeVisible();
    await expect(panel.getByPlaceholder("单项检索（Plex 慢时仍可用）")).toBeVisible();
    await expect(panel.getByText(/排队.*Plex.*路径核对.*组装/)).toBeVisible();
    await panel.getByRole("button", { name: "展开" }).click();
    await expect(panel.getByRole("checkbox", { name: "星轨档案 · 第 2 季" })).toBeChecked();
    await expect(panel.getByRole("button", { name: "错季改号预览" })).toBeVisible();
    await expect(panel.getByRole("button", { name: "视频与字幕配对" })).toBeVisible();

    // 附加目录读得慢时写明读到哪里，可以取消，再扫一次看到结果。
    let ready = false;
    let cancelled = 0;
    await page.route("**/api/plex/import/other-videos?*", async (route) => {
      if (route.request().method() === "DELETE") {
        cancelled += 1;
        ready = true;
        return route.fulfill({ json: { cancelled: true } });
      }
      return route.fulfill({
        json: ready
          ? { candidates: [], excluded: [{ path: "/x/NCOP.mkv", name: "NCOP.mkv", exclude_reason: "无字幕片尾" }] }
          : { state: "running", stage: "videos", done: 3, total: 41, elapsed: 12.4 },
      });
    });
    await panel.getByRole("button", { name: "Other 独立内容转移" }).click();
    const other = page.getByRole("region", { name: "Other 独立影片/剧集跨库转移" });
    await expect(other.getByRole("status")).toContainText("（3 / 41），已等 12 秒");
    await other.getByRole("button", { name: "取消扫描" }).click();
    await expect(other).toContainText("已取消扫描，没有改动任何文件");
    expect(cancelled).toBe(1);
    await other.getByRole("button", { name: "重新扫描" }).click();
    await expect(other).toContainText("保留原位的附加片段（1）");
    await other.getByRole("button", { name: "关闭" }).click();
    expect(cancelled).toBe(1);
    await panel.getByRole("button", { name: "认领所选（1）" }).click();
    await expect(panel.getByText(/认领了 1 张片单、2 集，已经在片库里/)).toBeVisible();
    // 认领完，清单上这一季变成「已在片库」，不能再选。
    await expect(panel.getByText("片库里已经有这一季")).toBeVisible();
    await expect(panel.getByRole("button", { name: "认领所选（0）" })).toBeDisabled();

    const find = async () =>
      (await (await request.get("/api/collections")).json()).items.find(
        (item: { library_root: string; targets?: { season: number }[] }) =>
          item.library_root === settings.tv_root && item.targets?.[0]?.season === 2,
      );
    // 认领只登记文件，片单的进度要等后台下一轮刷新才算出来：刚认领完的一瞬间还是 0 / 2，
    // 机器忙的时候（CI 上）就会读到，所以等它算好再看。
    await expect
      .poll(async () => (await find())?.progress, { timeout: 15_000 })
      .toMatchObject({ published: 2, total: 2 });
    const adopted = await find();

    // 已经认领的也能重新配对：两个视频对调，片单跟着改；撤销后完全还原。
    await panel.getByRole("button", { name: "视频与字幕配对" }).click();
    const pairing = panel.getByRole("region", { name: "视频与字幕配对" });
    const names = files.map((file) => path.basename(file));
    await pairing.getByLabel(`视频 ${names[0]} 目标集号`).selectOption("S02E02");
    await pairing.getByLabel(`视频 ${names[1]} 目标集号`).selectOption("S02E01");
    await pairing.getByRole("button", { name: "预览双时间轴" }).click();
    await expect(pairing).toContainText("这一季已经认领");
    await pairing.getByRole("button", { name: /^确认应用配对/ }).click();
    await expect(pairing).toContainText("片单里的集号、入库记录和字幕选择已一起更新");
    files.forEach((file, n) => expect(readFileSync(file).length).toBe(sample.length + (1 - n) + 3));
    await pairing.getByRole("button", { name: "撤销整组变更" }).click();
    await expect(pairing).toContainText("已撤销整组变更");
    await page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "片库" }).click();
    await expect(page.locator('a[href="#/collections/' + adopted.id + '"]').first()).toBeVisible();
    // 文件还是原来的两个，一个字节都没动。
    files.forEach((file, n) => expect(readFileSync(file).length).toBe(sample.length + n + 3));
  } finally {
    const listed = await (await request.get("/api/collections")).json();
    for (const item of listed.items) {
      if (item.library_root === settings.tv_root && item.targets?.[0]?.season === 2) {
        await request.delete("/api/collections/" + item.id);
      }
    }
    await request.put("/api/settings", { data: { plex_url: "", plex_token: "" } });
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
    rmSync(show, { recursive: true, force: true });
  }
});

test("附加剧集库保存后仍保留主库目录", async ({ page, request }) => {
  const initial = await (await request.get("/api/settings")).json();
  const extra = path.join(path.dirname(initial.tv_root), "TV-Extra");
  await page.goto("/#/settings?section=library&panel=roots");
  const field = page.getByLabel("附加剧集库", { exact: true });
  await field.fill(extra);
  await page.getByRole("button", { name: "保存设置" }).click();
  await expect.poll(async () => (await (await request.get("/api/settings")).json()).extra_tv_roots).toEqual([extra]);
  await page.reload();
  await expect(field).toHaveValue(extra);
  await expect(page.getByLabel("剧集库目录", { exact: true })).toHaveValue(initial.tv_root);
});
