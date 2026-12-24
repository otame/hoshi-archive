import { expect, test } from "./fixtures";

test("BD 多季合集只提交一次，按季展示进度，追番保持单季", async ({ page }) => {
  await page.goto("/#/work/tmdb/tv/900001");
  await page.getByRole("button", { name: "多季合集" }).click();
  const picker = page.getByRole("group", { name: "下载季" });
  await picker.getByRole("checkbox", { name: /特别篇/ }).check();
  await expect(picker).toContainText("共 14 集");
  await page.getByRole("button", { name: /^订阅追更/ }).click();
  await expect(page.getByLabel("下载季", { exact: true })).toHaveValue("1");
  await page.getByRole("button", { name: /^整季下载/ }).click();
  await expect(picker).toContainText("共 14 集");
  await picker.getByRole("button", { name: "全选" }).click();
  await expect(picker).toContainText("共 16 集");
  await page.getByRole("button", { name: "搜索片源", exact: true }).click();
  await page.locator(".release").first().getByRole("button", { name: "选择发行包" }).click();
  await page.getByRole("button", { name: "确认下载", exact: true }).click();
  await expect(page).toHaveURL(/collections\//);
  const progress = page.locator(".season-progress");
  await expect(progress).toContainText("入库 12/12", { timeout: 60000 });
  await expect(progress.getByText("入库 2/2")).toHaveCount(2);
  await page.getByRole("button", { name: "片源与下载" }).click();
  await expect(page.locator(".pathrow.transfer")).toHaveCount(1);
});

test("手机上导入种子后提示特别篇，原片单直接追加", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/work/tvdb/tv/810001");
  await page.getByRole("button", { name: /^整季下载/ }).click();
  const names = [...Array.from({ length: 12 }, (_, i) =>
    "S01E" + String(i + 1).padStart(2, "0") + ".mkv"), "SP01.mkv", "Twi-Yaba.mkv", "NCOP.mkv"];
  const files = names.map((name) => "d6:lengthi1e4:pathl" + name.length + ":" + name + "ee").join("");
  const buffer = Buffer.from("d4:infod5:filesl" + files + "e4:name13:Show Complete6:pieces20:abcdefghijklmnopqrstee");
  await page.getByText("手动导入磁力或种子").click();
  await page.getByLabel("原始种子", { exact: true }).setInputFiles({
    name: "Show.torrent", mimeType: "application/x-bittorrent", buffer,
  });
  await page.getByRole("button", { name: "提交原始种子" }).click();
  await expect(page).toHaveURL(/collections\//);
  const url = page.url();
  await expect(page.locator(".archive-scope")).toContainText("已识别 1/2 集");
  await page.getByRole("checkbox", { name: /特别篇/ }).check();
  await page.getByLabel("Twi-Yaba.mkv 对应集号").selectOption("S00E02");
  await expect(page.locator(".scope-totals")).toContainText("追加后共 14 集：已入库 0 · 待入库 2 · 未播 0 · 缺片 12");
  await page.getByRole("button", { name: /追加并重新整理/ }).click();
  await expect(page.locator(".season-progress")).toContainText("特别篇");
  await expect(page).toHaveURL(url);
  await expect(page.locator(".ep-row")).toHaveCount(14);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.reload();
  await expect(page.locator(".ep-row")).toHaveCount(14);
});
