import { expect, test } from "./fixtures";

const keys = Array.from(
  { length: 12 },
  (_, i) => "S01E" + String(i + 1).padStart(2, "0"),
);

test("整包重排时可以给单个文件选集或忽略", async ({ page, request }) => {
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
    const pack = search.items.find((i: { type: string }) => i.type === "bdrip");
    expect(
      (await request.post(path + "/transfers", { data: { release_id: pack.id } })).ok(),
    ).toBeTruthy();
    const videos = async () =>
      (((await (await request.get(path)).json()).report.videos || []) as {
        keys: string[];
        mapping: string | null;
        bonus?: string | null;
      }[]).filter((v) => !v.bonus);
    await expect.poll(async () => (await videos()).length).toBe(12);

    await page.goto("/#/collections/" + path.split("/").pop());
    await page.getByText("修正文件与目标集的对应").click();
    const picks = page.getByLabel("要重排的文件").getByRole("combobox");
    const shown = (n: number) => picks.nth(n).locator("option:checked");
    await expect(picks).toHaveCount(12);
    await expect(shown(11)).toContainText("按顺序：S01E12");

    // 从第二集排起就多出一个文件；忽略第一个，其余的正好排下。
    await page.getByLabel("第一个文件对应").selectOption("S01E02");
    await expect(shown(11)).toContainText("后面没有集了");
    const save = page.getByRole("button", { name: "保存这 12 个对应" });
    await expect(save).toBeDisabled();
    await picks.nth(0).selectOption("ignore");
    await expect(shown(1)).toContainText("按顺序：S01E02");
    await expect(shown(11)).toContainText("按顺序：S01E12");
    await expect(save).toBeEnabled();

    // 单独选走的集从顺序里让出来，后面的文件自动补上。
    await picks.nth(2).selectOption("S01E04");
    await expect(shown(3)).toContainText("按顺序：S01E03");
    await expect(shown(4)).toContainText("按顺序：S01E05");
    // 两个文件选了同一集时不能保存。
    await picks.nth(3).selectOption("S01E04");
    await expect(page.getByText(/S01E04 指定给了不止一个文件/)).toBeVisible();
    await expect(save).toBeDisabled();
    // 说明是一集拆成的两段就能保存；改回去以后仍按重复处理。
    await page.getByRole("button", { name: "它们是同一集的连续几段" }).click();
    await expect(page.getByLabel("要重排的文件").getByText(/^第 [12] 段/)).toHaveCount(2);
    await expect(save).toBeEnabled();
    await picks.nth(3).selectOption("");
    await save.click();

    await expect
      .poll(async () => (await videos()).map((v) => v.keys.join()))
      .toEqual(["", "S01E02", "S01E04", "S01E03", ...keys.slice(4)]);
    expect((await videos()).every((v) => v.mapping === "manual")).toBe(true);

    // 重新打开页面，看到的就是存下来的样子。
    await page.reload();
    await page.getByText("修正文件与目标集的对应").click();
    await expect(shown(0)).toHaveText("忽略，不入库");
    await expect(shown(2)).toContainText("S01E04");
    await expect(page.getByRole("button", { name: "已经是这个对应" })).toBeDisabled();

    // 自动归入 Other 的附加视频不占整包的顺序，单独列出来，可以逐个忽略再改回来。
    const bonus = page.getByRole("region", { name: "附加视频" });
    await expect(bonus.getByRole("listitem")).toHaveCount(1);
    await expect(bonus).toContainText("自动归入");
    await expect(bonus.getByRole("button", { name: "附加视频没有改动" })).toBeDisabled();
    await bonus.getByRole("combobox").selectOption("ignore");
    await bonus.getByRole("button", { name: "保存这 1 个附加视频" }).click();
    await expect(bonus).toContainText("已忽略");
    // 预览里同样看得到它的去留，勾回来就重新放进 Other。
    await page.getByRole("button", { name: "入库预览", exact: true }).click();
    await page.getByRole("button", { name: "生成预览" }).click();
    const extras = page.getByRole("group", { name: "附加视频的去留" });
    await expect(extras).toContainText("忽略的文件不入库");
    await expect(extras.getByRole("checkbox")).not.toBeChecked();
    await extras.getByRole("checkbox").check();
    await extras.getByRole("button", { name: "保存附加视频的去留并重新生成预览" }).click();
    await expect(extras).toContainText(/→ .*Other/);
    await expect(extras.getByRole("checkbox")).toBeChecked();
  } finally {
    await request.delete(path).catch(() => {});
  }
});

test("多个文件抢同一集时列出旁证，整包重排放在前面，保存后保留旧结果", async ({ page, request }) => {
  const created = await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" }, keys },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const id = (await created.json()).id as string;
  const sent: unknown[] = [];
  let updating = false;
  await page.route("**/api/collections/" + id, async (route) => {
    const c = await (await route.fetch()).json();
    const clash = (key: string) => ({
      id: id + "." + key, code: "MAPPING_CONFLICT", key, message: "多个文件对应同一集，请确认或忽略其中一个",
      assets: [
        { relative: "Pack/" + key + ".mkv", asset_id: "tr:" + key, duration_seconds: 1440 },
        {
          relative: "Pack/Comic/" + key + ".mkv", asset_id: "tr:comic" + key,
          kind: "comic", duration_seconds: 180, specials: ["S00E03"],
        },
      ],
    });
    await route.fulfill({ json: {
      ...c,
      mapping_progress: { saved: updating ? 4 : 0, checked: updating ? 1 : 0, updating },
      report: {
        ...c.report,
        rows: c.targets.map((t: { key: string }) => ({
          ...t, status: "mapping_conflict", downloaded: true, issues: [clash(t.key)],
        })),
      },
    } });
  });
  await page.route("**/api/issues/**", async (route) => {
    sent.push(route.request().postDataJSON());
    updating = true;
    await route.fulfill({ json: {} });
  });
  try {
    await page.goto("/#/collections/" + id);
    await expect(page.getByText("12 处集号有冲突或没对上")).toBeVisible();
    await page.getByRole("button", { name: "整包按顺序排" }).click();
    await expect(page.locator("#mapping-fix")).toHaveAttribute("open", "");

    await page.getByRole("button", { name: /^S01E01/ }).click();
    const comic = page.getByLabel("对应同一集的文件").getByRole("listitem").nth(1);
    await expect(comic).toContainText("目录 Pack/Comic · 看起来是漫画 · 片长 3 分钟 · 片长与 S00E03 相近");
    await comic.getByRole("button", { name: "放进 Other" }).click();
    await expect.poll(() => sent).toEqual([
      { action: "resequence", mappings: { "tr:comicS01E01": [] }, extras: ["tr:comicS01E01"] },
    ]);
    const strip = page.getByRole("group", { name: "集号更新" });
    await expect(strip).toContainText("已保存 4 项集号，已核对 1 项");
    await expect(page.locator(".ep-row").first()).toContainText("映射冲突");
    updating = false;
    await expect(strip).toHaveCount(0);
    await page.getByRole("button", { name: /^S01E02/ }).click();
    await page.getByRole("button", { name: "这些是同一集的连续 2 段" }).last().click();
    const parts = ["tr:comicS01E02", "tr:S01E02"];
    await expect.poll(() => sent[1]).toEqual({
      action: "resequence", mappings: Object.fromEntries(parts.map((id) => [id, ["S01E02"]])),
      extras: [], parts: { S01E02: parts },
    });
  } finally {
    // 保存后页面还会重读详情；先撤掉拦截再删片单，免得处理函数读到 404。
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await request.delete("/api/collections/" + id).catch(() => {});
  }
});
