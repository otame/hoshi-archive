import { expect, test } from "./fixtures";

test("同一季的两个小剧场都从 01 开始，可按集补录并保留待核对文件", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/work/tvdb/tv/810001");
  await page.getByRole("button", { name: /^整季下载/ }).click();
  const first = "Break Time Cheers for Me [01].mkv";
  const second = "Break Time Golden Lion [01].mkv";
  const names = [...Array.from({ length: 12 }, (_, i) =>
    ["S01E" + String(i + 1).padStart(2, "0") + ".mkv"]), ["迷你动画", first], ["迷你动画", second]];
  const files = names.map((parts) => "d6:lengthi1e4:pathl" +
    parts.map((s) => Buffer.byteLength(s) + ":" + s).join("") + "ee").join("");
  const buffer = Buffer.from("d4:infod5:filesl" + files + "e4:name13:Show Complete6:pieces20:abcdefghijklmnopqrstee");
  await page.getByText("手动导入磁力或种子").click();
  await page.getByLabel("原始种子", { exact: true }).setInputFiles({
    name: "Show.torrent", mimeType: "application/x-bittorrent", buffer,
  });
  await page.getByRole("button", { name: "提交原始种子" }).click();
  const scope = page.locator(".archive-scope");
  await expect(scope).toContainText("共 2 个文件待核对");
  const search = scope.getByLabel("搜索集号或标题");
  await search.fill("特别篇 2");
  const a = scope.getByLabel(first + " 对应集号");
  const b = scope.getByLabel(second + " 对应集号");
  await expect(a.locator("option[value=S00E02]")).toHaveCount(1);
  await expect(a.locator("option[value=S00E01]")).toHaveCount(0);
  await search.clear();
  await scope.getByLabel("全选文件").check();
  await scope.getByLabel("连续编号起始集").selectOption("S00E01");
  await scope.getByText("按显示顺序连续编号").click();
  await expect(a).toHaveValue("S00E01");
  await expect(b).toHaveValue("S00E02");
  await b.selectOption("S00E01");
  const submit = scope.getByRole("button", { name: /追加并重新整理/ });
  await expect(submit).toBeDisabled();
  await b.selectOption("");
  await expect(submit).toContainText("新增 1 集");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await submit.click();
  await expect(page.locator(".ep-row")).toHaveCount(13);
  await expect(scope).toContainText("共 1 个文件待核对");
  await b.selectOption("extra");
  await submit.click();
  await expect(scope).not.toContainText("待核对");
  await page.reload();
  await expect(page.locator(".ep-row")).toHaveCount(13);
});
