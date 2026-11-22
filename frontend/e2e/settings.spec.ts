import { expect, test } from "@playwright/test";

test("目录设置说明入库后的清理方式，移除保种写入选项", async ({ page }) => {
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "目录与入库" }).click();
  await expect(page.getByRole("textbox", { name: "下载目录", exact: true })).toBeVisible();
  await expect(page.getByText(/入库并校验后.*删除对应的源文件/)).toBeVisible();
  await expect(page.getByRole("combobox", { name: "写入方式" })).toHaveCount(0);
});

test("API 草稿可直接测试，密钥有独立显示开关", async ({ page }) => {
  await page.goto("/#/settings");
  const field = page.getByRole("textbox", {
    name: "TMDB API Key / Read Access Token",
  });
  await field.fill("example-credential-not-stored");
  await expect(field).toHaveAttribute("type", "text");
  await expect(field).toHaveClass(/masked-secret/);
  await expect(field).toHaveAttribute("autocomplete", "off");
  await page
    .getByRole("button", { name: "显示TMDB API Key / Read Access Token" })
    .click();
  await expect(field).not.toHaveClass(/masked-secret/);
  const captured = page.waitForRequest(
    (req) =>
      req.url().endsWith("/api/settings/test") && req.method() === "POST",
  );
  await page.getByRole("button", { name: "测试TMDB", exact: true }).click();
  expect((await captured).postDataJSON()).toEqual({
    service: "tmdb",
    draft: { tmdb_token: "example-credential-not-stored" },
  });
  await expect(
    page.getByText("本地演示连接正常", { exact: false }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "保存设置" })).toBeEnabled();
  await page.reload();
  await expect(field).toHaveValue("");
  await expect(
    page.getByRole("button", { name: "关于", exact: true }),
  ).toHaveCount(0);
  await expect(page.getByText("已启用真实服务", { exact: true })).toHaveCount(
    0,
  );
  const qb = page.locator("section").filter({
    has: page.getByRole("heading", { name: "qBittorrent", exact: true }),
  });
  await expect(qb.getByRole("textbox")).toHaveCount(2);
  await expect(
    qb.getByRole("textbox", { name: "qBittorrent API Key" }),
  ).toBeVisible();
});

test("网络代理支持选择服务并测试未保存的地址", async ({ page }) => {
  await page.route("**/api/settings/test", (route) =>
    route.fulfill({ json: { ok: true, message: "Bangumi 连通" } }),
  );
  await page.goto("/#/settings");
  await page.getByRole("button", { name: "网络代理", exact: true }).click();
  await page.getByRole("combobox", { name: "代理模式" }).selectOption("custom");
  await page
    .getByRole("textbox", { name: "HTTP(S) 代理地址" })
    .fill("http://lan-proxy:8080");
  await page.getByRole("checkbox", { name: "TMDB", exact: true }).check();
  const captured = page.waitForRequest((req) =>
    req.url().endsWith("/api/settings/test"),
  );
  await page.getByRole("button", { name: "测试网络（Bangumi）" }).click();
  const draft = (await captured).postDataJSON().draft;
  expect(draft.proxy_url).toBe("http://lan-proxy:8080");
  expect(draft.proxy_services).toEqual(["bangumi", "nyaa", "dmhy", "tmdb"]);
  await expect(
    page.getByRole("button", { name: "测试Nyaa", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "测试动漫花园", exact: true }),
  ).toBeVisible();
  await expect(page.getByText("Bangumi 连通", { exact: true })).toBeVisible();
  await page.reload();
  await page.getByRole("button", { name: "网络代理", exact: true }).click();
  await expect(page.getByRole("combobox", { name: "代理模式" })).toHaveValue(
    "inherit",
  );
  await expect(
    page.request.get("/licenses.html").then((r) => r.status()),
  ).resolves.toBe(200);
});
