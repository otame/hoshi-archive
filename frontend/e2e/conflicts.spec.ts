import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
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
    const episode = (key: string) => page.locator("button.ep-row").filter({ hasText: new RegExp("^" + key) });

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
    await page.route("**/media-check", async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      if (body.items.length > 1) {
        const [first] = body.items;
        body.counts.duration = 1;
        first.status = "warning";
        first.durations = {
          verdict: "conflict",
          conclusion: "时长记录互相矛盾：容器写 17.64 秒，视频轨有 23:49（34,286 个样本）。",
          advice: "先播放到后半段，或只对这一集抽样解码。",
          sources: [
            { source: "plex", seconds: 20, samples: null, path: "/plex/01.mp4" },
            { source: "container", seconds: 17.64, samples: null, path: first.path },
            { source: "video", seconds: 1429, samples: 34286, path: first.path },
          ],
        };
      }
      return route.fulfill({ response, json: body });
    });
    await page.getByRole("button", { name: "轻量媒体检查" }).click();
    const checkRegion = page.getByRole("region", { name: "媒体健康检查结果" });
    await expect(checkRegion).toContainText("轻量检查");
    await expect(checkRegion).toContainText("容器异常");
    await expect(checkRegion).toContainText("解码/帧错误");
    await expect(checkRegion).toContainText("字幕时间轴");
    // 时长互相矛盾只提醒核对，三处的数值和路径都列出来，不要求整季抽样。
    const durations = checkRegion.locator('[data-duration="conflict"]');
    await expect(durations).toContainText("建议：先播放到后半段");
    await durations.getByText("各处记录的时长").click();
    await expect(durations.getByRole("listitem")).toHaveText([
      /Plex 20 秒.*\/plex\/01\.mp4/, /容器 17\.64 秒/, /视频轨 23:49（34,286 个样本）/,
    ]);
    await expect(checkRegion.getByRole("button", { name: /个异常文件抽样解码/ })).toHaveCount(0);
    await checkRegion.getByRole("button", { name: "抽样解码" }).first().click();
    await expect(checkRegion).toContainText("抽样解码通过（片头/中段/片尾，非全片解码）");
    await expect(checkRegion).not.toContainText("全片解码通过");
  } finally {
    await request.delete(path).catch(() => {});
  }
});

test("预览列出没有自动换掉的旧文件，勾选后才移除", async ({ page, request }) => {
  // 演示片库整个文件共用，换一部前面没有入过库的。
  const keys = Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0"));
  const created = await request.post("/api/collections", {
    data: {
      work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" },
      keys,
      policy: { preview: true, text_only: true },
    },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const path = "/api/collections/" + (await created.json()).id;
  try {
    const search = await (
      await request.post(path + "/searches", { data: { sources: ["nyaa"] } })
    ).json();
    const pack = search.items.find((i: { type: string }) => i.type === "web");
    await request.post(path + "/transfers", { data: { release_id: pack.id } });
    const rows = async () => ((await (await request.get(path)).json()).report.rows || []) as
      { status: string; destination: string }[];
    await expect.poll(async () => (await rows()).map((r) => r.status), { timeout: 30_000 })
      .toEqual(keys.map(() => "ready"));
    // 同一季目录里早就放着一份别的命名的第 1 集，还带着花絮。
    const folder = dirname((await rows())[0].destination);
    const old = folder + "/Old Release - S01E01.mkv";
    const reel = folder + "/Old Release - Menu.mkv";
    mkdirSync(folder, { recursive: true });
    for (const place of [old, reel]) writeFileSync(place, Buffer.concat([sample, Buffer.from(mark)]));

    await page.goto("/#/collections/" + path.split("/").pop());
    await page.getByRole("button", { name: "入库预览", exact: true }).click();
    await page.getByRole("button", { name: "生成预览" }).click();
    const others = page.getByRole("group", { name: "媒体库里的其他版本" });
    await expect(others).toContainText(old);
    await expect(others).not.toContainText(reel);
    const pick = others.getByRole("checkbox");
    await expect(pick).not.toBeChecked();
    await pick.check();
    await others.getByRole("button", { name: "保存选择并重新生成预览" }).click();
    await expect(page.getByLabel("计划汇总")).toContainText("替换旧版1");
    await expect(pick).toBeChecked();
    // 只是选了，还没执行。
    expect(existsSync(old)).toBe(true);
    await page.getByRole("button", { name: "执行此计划" }).click();
    await expect.poll(async () => (await rows()).map((r) => r.status), { timeout: 30_000 })
      .toEqual(keys.map(() => "published"));
    await expect.poll(() => existsSync(old)).toBe(false);
    expect(existsSync(reel)).toBe(true);
  } finally {
    await request.delete(path).catch(() => {});
  }
});
