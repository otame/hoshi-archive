import { expect, test } from "./fixtures";

const keys = Array.from({ length: 12 }, (_, i) => "S01E" + String(i + 1).padStart(2, "0"));

test("没有文件的集可以标为不计入，也能加回来", async ({ page, request }) => {
  const created = await request.post("/api/collections", {
    data: { work_ref: { provider: "tmdb", kind: "tv", source_id: "900001" }, keys },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const { id } = await created.json();
  try {
    await page.goto("/#/collections/" + id + "?tab=targets");
    const episode = page.locator(".ep-row", { hasText: "S01E12" });
    const leftOut = page.getByRole("list", { name: "不计入片单的集" });
    await episode.click();
    await page.getByRole("button", { name: "没有这一集，不计入片单" }).click();
    await expect(leftOut).toContainText("S01E12");
    await expect(page.locator(".ep-row")).toHaveCount(11);
    await page.getByRole("button", { name: "重新计入 S01E12" }).click();
    await expect(page.locator(".ep-row")).toHaveCount(12);
    await expect(leftOut).toHaveCount(0);
  } finally {
    await request.delete("/api/collections/" + id);
  }
});
