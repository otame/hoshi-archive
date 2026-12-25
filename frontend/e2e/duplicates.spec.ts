import { linkSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test } from "./fixtures";

const sample = readFileSync(
  fileURLToPath(new URL("../../backend/media/fixtures/sample.mkv", import.meta.url)),
);
const keys = Array.from({ length: 6 }, (_, i) => "S01E0" + (i + 1));

test("片单页重复版本检查只读展示硬链接、重复副本、多版本及阻断原因", async ({
  page,
  request,
}) => {
  const created = await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "tv", source_id: "900022" },
      keys,
      policy: { preview: false, text_only: true },
    },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const id = (await created.json()).id as string;
  const path = "/api/collections/" + id;
  try {
    const search = await (
      await request.post(path + "/searches", { data: { sources: ["nyaa"] } })
    ).json();
    const pack = search.items.find((i: { type: string }) => i.type === "web");
    expect(
      (await request.post(path + "/transfers", { data: { release_id: pack.id } })).ok(),
    ).toBeTruthy();

    type Row = { key: string; status: string; destination?: string };
    const rows = async () =>
      ((await (await request.get(path)).json()).report.rows || []) as Row[];
    await expect.poll(async () => (await rows()).map((r) => r.status), { timeout: 30_000 }).toEqual(
      keys.map(() => "published"),
    );

    const destByKey = new Map((await rows()).map((r) => [r.key, r.destination!]));
    const ep1 = destByKey.get("S01E01")!;
    const ep2 = destByKey.get("S01E02")!;
    const seasonDir = dirname(ep1);
    const altSeasonDir = join(dirname(seasonDir), "Season 01");
    mkdirSync(altSeasonDir, { recursive: true });

    // S01E01：跨目录硬链接 -> 分类为硬链接，不计可释放空间。
    const ep1Link = join(altSeasonDir, "[AltSub] Starlight - S01E01.mkv");
    linkSync(ep1, ep1Link);

    // S01E02：独立重复副本 + 独有外挂字幕 -> 分类为重复副本，提示独有字幕阻断。
    const ep2Dup = join(seasonDir, "[MirrorSub] Starlight - S01E02.mkv");
    writeFileSync(ep2Dup, readFileSync(ep2));
    const ep2Sub = join(seasonDir, "[MirrorSub] Starlight - S01E02.zh-Hant.ass");
    writeFileSync(
      ep2Sub,
      "[Script Info]\nScriptType: v4.00+\n[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,獨有字幕\n",
    );

    // S01E03：大小不同的多版本 -> 分类为多版本，提示内容不同阻断。
    const ep3Ver = join(seasonDir, "[OtherVer] Starlight - S01E03.mkv");
    writeFileSync(ep3Ver, Buffer.concat([sample, Buffer.from("alternate-version-bytes")]));

    await page.goto("/#/collections/" + id);
    await page.getByRole("button", { name: "重复版本", exact: true }).click();

    const panel = page.getByRole("region", { name: "重复版本检查" });
    await expect(panel.getByRole("heading", { name: "重复版本检查" })).toBeVisible();
    await expect(panel).toContainText("仅为只读检查清单，不会删除或改动任何文件");

    const summary = panel.locator('[aria-label="查重汇总"]');
    await expect(summary).toContainText("发现分组3");
    await expect(summary).toContainText("硬链接1");
    await expect(summary).toContainText("重复副本1");
    await expect(summary).toContainText("多版本1");

    const g1 = panel.getByRole("article", { name: "S01E01" });
    await expect(g1).toContainText("硬链接");
    await expect(g1).toContainText("已阻断自动清理");
    await expect(g1).toContainText("均为同一文件的硬链接");
    await expect(g1).toContainText("星轨管理");
    await expect(g1).toContainText("未纳管");

    const g2 = panel.getByRole("article", { name: "S01E02" });
    await expect(g2).toContainText("重复副本");
    await expect(g2).toContainText("独有字幕");
    await expect(g2).toContainText("存在独有外挂字幕");

    const g3 = panel.getByRole("article", { name: "S01E03" });
    await expect(g3).toContainText("多版本");
    await expect(g3).toContainText("文件内容不同");

    // 严格只读：检查清单内不能有任何删除/清理按钮。
    await expect(panel.getByRole("button", { name: /删除|清理|移除/ })).toHaveCount(0);

    // H48：版本特征与发行清单核对（只读）同样可用且不触发任何写入。
    const editionPanel = page.getByRole("region", { name: "版本特征与发行清单核对" });
    await expect(editionPanel).toBeVisible();
    await editionPanel.getByRole("button", { name: "核对版本特征" }).click();
    await expect(editionPanel.getByRole("status")).toContainText(/绝不据此自动覆盖或删除|绝不自动覆盖或删除/);
    await expect(editionPanel.getByText(/文件名标注：/).first()).toBeVisible();
    await expect(editionPanel.getByRole("button", { name: /删除|清理|移除|覆盖/ })).toHaveCount(0);

    // 磁盘上的文件全部保持原样。
    expect(readFileSync(ep2Dup).length).toBeGreaterThan(0);
    expect(readFileSync(ep3Ver).length).toBeGreaterThan(0);
  } finally {
    await request.delete(path).catch(() => {});
  }
});
