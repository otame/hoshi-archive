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
      ((await (await request.get(path)).json()).report.videos || []) as {
        keys: string[];
        mapping: string | null;
      }[];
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
  } finally {
    await request.delete(path).catch(() => {});
  }
});
