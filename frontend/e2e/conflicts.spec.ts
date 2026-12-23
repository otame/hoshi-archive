import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test } from "./fixtures";

const sample = readFileSync(
  fileURLToPath(new URL("../../backend/media/fixtures/sample.mkv", import.meta.url)),
);
const mark = "别的工具放的";
const keys = Array.from({ length: 6 }, (_, i) => "S01E0" + (i + 1));

// 演示后端和用例在同一台机器上：先用预览单问出入库位置，在那里放好别的文件，再正常下载。
test("目标冲突时对比两个文件，单集选择或一起处理", async ({ page, request }) => {
  const order = async (preview: boolean) => {
    const created = await request.post("/api/collections", {
      data: {
        work_ref: { provider: "tmdb", kind: "tv", source_id: "900022" },
        keys,
        policy: { preview, text_only: true },
      },
    });
    expect(created.ok(), await created.text()).toBeTruthy();
    const path = "/api/collections/" + (await created.json()).id;
    const search = await (
      await request.post(path + "/searches", { data: { sources: ["nyaa"] } })
    ).json();
    const pack = search.items.find((i: { type: string }) => i.type === "web");
    expect(
      (await request.post(path + "/transfers", { data: { release_id: pack.id } })).ok(),
    ).toBeTruthy();
    return path;
  };
  type Row = { status: string; destination: string };
  const rows = async (path: string) =>
    ((await (await request.get(path)).json()).report.rows || []) as Row[];
  const states = async (path: string) => (await rows(path)).map((r) => r.status);

  const draft = await order(true);
  await expect.poll(() => states(draft), { timeout: 30_000 }).toEqual(keys.map(() => "ready"));
  const places = (await rows(draft)).map((r) => r.destination);
  await request.delete(draft);
  for (const place of places.slice(0, 4)) {
    mkdirSync(dirname(place), { recursive: true });
    writeFileSync(place, Buffer.concat([sample, Buffer.from(mark)]));
  }
  const old = (n: number) => readFileSync(places[n]).includes(mark);

  const path = await order(false);
  try {
    await expect.poll(() => states(path), { timeout: 30_000 }).toEqual([
      ...Array(4).fill("target_conflict"), "published", "published",
    ]);
    await page.goto("/#/collections/" + path.split("/").pop());
    await expect(page.getByText(/在媒体库里已有其他版本，请选择留下哪个/)).toBeVisible();
    const episode = (key: string) => page.getByRole("button", { name: new RegExp("^" + key) });

    // 没定下留哪个之前不谈字幕，也不能点补字幕的按钮。
    await expect(episode("S01E01")).toContainText("字幕未检查");
    await episode("S01E01").click();
    const table = page.getByRole("table");
    await expect(table).toContainText("Orbit · WEB");
    await expect(table).toContainText("不在片库记录里");
    await expect(table).toContainText("帧率");
    await expect(table).toContainText("fps");
    await expect(page.getByRole("button", { name: "不再为此集补字幕" })).toHaveCount(0);
    await expect(table).toContainText("外挂 简体中文");

    // 替换要再确认一次，写明会删哪个文件。
    await page.getByRole("button", { name: "换成新下载的", exact: true }).click();
    const confirm = page.getByRole("group", { name: "确认换成新下载的" });
    await expect(confirm).toContainText(places[0]);
    expect(old(0)).toBe(true);
    await confirm.getByRole("button", { name: "确认替换" }).click();
    await expect(episode("S01E01")).toContainText("已入库");
    expect(old(0)).toBe(false);

    await episode("S01E02").click();
    await page.getByRole("button", { name: "保留库里的", exact: true }).click();
    await expect(episode("S01E02")).toContainText("已入库");
    expect(old(1)).toBe(true);

    // 剩下两集一起换。
    const batch = page.getByRole("group", { name: "处理目标冲突" });
    await expect(batch).toContainText("2 集在媒体库里已有其他版本");
    await batch.getByRole("button", { name: "全部换成新下载的" }).click();
    await expect(batch).toContainText("S01E03、S01E04 换成新下载的版本？");
    await batch.getByRole("button", { name: "确认替换" }).click();
    await expect.poll(() => states(path)).toEqual(keys.map(() => "published"));
    expect([old(2), old(3)]).toEqual([false, false]);
    await expect(batch).toHaveCount(0);

    // 轻量媒体检查 + 抽样解码：展示检查强度、分栏统计，且抽样解码不标成全片解码通过。
    await page.getByRole("button", { name: "轻量媒体检查" }).click();
    const checkRegion = page.getByRole("region", { name: "媒体健康检查结果" });
    await expect(checkRegion).toContainText("轻量检查");
    await expect(checkRegion).toContainText("容器异常");
    await expect(checkRegion).toContainText("解码/帧错误");
    await expect(checkRegion).toContainText("字幕时间轴");
    await checkRegion.getByRole("button", { name: "抽样解码" }).first().click();
    await expect(checkRegion).toContainText("抽样解码通过（片头/中段/片尾，非全片解码）");
    await expect(checkRegion).not.toContainText("全片解码通过");
  } finally {
    await request.delete(path).catch(() => {});
  }
});
