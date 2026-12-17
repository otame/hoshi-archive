import { expect, test } from "./fixtures";

test("海报只匹配到系列时按首播日选季，手动改选后不再覆盖", async ({ page }) => {
  await page.goto("/#/wall");
  await page.getByRole("button", { name: /^筛选条件/ }).click();
  await page.getByLabel("年份", { exact: true }).selectOption("2023");
  await page.getByRole("button", { name: "春季", exact: true }).click();
  await page.locator(".poster").filter({ hasText: "星轨档案" }).click();
  const picker = page.getByLabel("下载季", { exact: true });
  await expect(picker).toHaveValue("1");
  await expect(page.getByText("按首播日期匹配")).toBeVisible();
  await expect(page.getByRole("button", { name: "搜索片源", exact: true })).toBeEnabled();
  await picker.selectOption("2");
  await page.getByRole("button", { name: /^订阅追更/ }).click();
  await page.getByRole("button", { name: /^整季下载/ }).click();
  await expect(picker).toHaveValue("2");
  await expect(page.getByText("按首播日期匹配")).toHaveCount(0);
  await page.reload();
  await expect(picker).toHaveValue("1");
});

test("单季直接可搜，已核实的分割放送不扩成整季，明确传入的整季优先", async ({ page }) => {
  const picker = page.getByLabel("下载季", { exact: true });
  await page.goto("/#/work/tmdb/tv/900003?subject=3302");
  await expect(picker).toHaveValue("1");
  await expect(page.getByRole("button", { name: "搜索片源", exact: true })).toBeEnabled();
  await page.goto("/#/work/tmdb/tv/900001?subject=3304");
  await expect(picker).toHaveValue("mapped");
  await expect(page.getByText("整季 6 集", { exact: true })).toBeVisible();
  await page.goto("/#/work/tmdb/tv/900001?subject=3304&keys=S02E01,S02E02");
  await expect(picker).toHaveValue("2");
  await page.goto("/#/work/tmdb/tv/900001?subject=3301&keys=S01E07,S01E08");
  await expect(picker).toHaveValue("");
  await expect(page.getByText("原集段无法核实，请重新选季")).toBeVisible();
});
