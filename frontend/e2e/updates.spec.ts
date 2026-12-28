import { expect, Page, test } from "./fixtures";

// 演示后端不能更新：这里用虚构的 /api/updates 响应走完页面上的流程。
type Status = Record<string, unknown>;

const RELEASE = {
  version: "9.1.0",
  channel: "stable",
  published_at: "2026-01-02T03:04:05Z",
  notes: "## 新功能\n- 支持 **应用内更新**\n- 见 [说明](https://example.com/notes)\n\n<img src=x onerror=alert(1)>",
  url: "https://github.com/example/releases/tag/v9.1.0",
  download_size: 3 * 1024 * 1024,
  requires_full_upgrade: false,
  full_upgrade_reason: "",
};
const JOB = {
  version: "9.1.0",
  backup: true,
  phase: "downloading",
  done: 1024 * 1024,
  total: 3 * 1024 * 1024,
  waiting: [],
  error: "",
  cancellable: true,
};
const IDLE: Status = {
  supported: true,
  unsupported_reason: "",
  install_method: "docker",
  version: "9.0.0",
  base_version: "9.0.0",
  channel: "stable",
  available: RELEASE,
  checked_at: 1767323045,
  check_error: "",
  busy: [],
  job: null,
  last: null,
  confirming: false,
};

/** 接管更新接口。改 server.status 就是换服务端的状态，null 表示服务正在重启、连不上。 */
async function mockUpdates(page: Page, initial: Status) {
  const server = { status: initial as Status | null, installs: [] as unknown[] };
  await page.route(/\/api\/(health|updates(\/\w+)?)$/, async (route) => {
    const { status } = server;
    if (!status) return route.abort("connectionrefused");
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/health") return route.fulfill({ json: { status: "ok", version: status.version } });
    if (path === "/api/updates/install") {
      const body = route.request().postDataJSON();
      server.installs.push(body);
      if ((status.busy as unknown[]).length && !body.when)
        return route.fulfill({
          status: 409,
          json: { detail: "还有任务正在处理", code: "UPDATE_BUSY", busy: status.busy },
        });
      server.status = { ...status, job: JOB };
      return route.fulfill({ status: 202, json: server.status });
    }
    return route.fulfill({ json: status });
  });
  return server;
}

test("有新版本时在导航提示，忙碌时先问，更新分阶段推进，重启后刷新到新版本", async ({ page }) => {
  const server = await mockUpdates(page, {
    ...IDLE,
    media_queue: { publication: 2, review: 415, inspection: 8 },
    busy: [
      { key: "worker", label: "入库整理", count: 2 },
      { key: "archive_review", label: "归档复查", count: 415 },
    ],
  });
  await page.goto("/#/wall");
  const settings = page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "设置" });
  await expect(settings).toHaveAttribute("aria-description", "有新版本");
  await page.getByLabel("更多").click();
  await page.getByRole("link", { name: "新版本 9.1.0" }).click();
  await expect(page).toHaveURL(/section=system/);
  // 看过这个版本就不再在导航上提示。
  await expect(settings).not.toHaveAttribute("aria-description", /.+/);

  const release = page.getByRole("region", { name: "新版本 9.1.0" });
  const queue = page.getByRole("group", { name: "片单队列" });
  await expect(queue).toContainText("待入库 2");
  await expect(queue).toContainText("归档复查 415");
  await expect(queue).toContainText("只读巡检 8");
  await expect(release).toContainText("需下载 3 MiB");
  await expect(release.getByRole("heading", { name: "新功能" })).toBeVisible();
  await expect(release.getByRole("link", { name: "说明" })).toHaveAttribute("href", "https://example.com/notes");
  // 更新说明里的 HTML 只当文字显示。
  await expect(release.locator("img")).toHaveCount(0);
  await expect(release).toContainText("<img src=x");

  await release.getByLabel("更新前备份数据库").uncheck();
  await release.getByRole("button", { name: "立即更新" }).click();
  const choice = release.getByRole("group", { name: "有任务正在处理" });
  await expect(choice).toContainText("入库整理 2 项");
  await expect(choice).toContainText("归档复查 415 项");
  await expect(choice.getByRole("button", { name: "等 15 秒，超时取消更新" })).toBeVisible();
  await choice.getByRole("button", { name: "等手头的做完再更新" }).click();
  expect(server.installs).toEqual([
    { version: "9.1.0", backup: false, when: null },
    { version: "9.1.0", backup: false, when: "idle" },
  ]);

  const step = page.getByRole("list", { name: "更新进度" }).locator("[aria-current=step]");
  await expect(step).toHaveText("下载");
  await expect(page.getByText("已下载 1 MiB，共 3 MiB")).toBeVisible();
  await expect(page.getByRole("button", { name: "取消更新" })).toBeVisible();
  server.status = { ...IDLE, job: { ...JOB, phase: "backing_up", cancellable: false } };
  await expect(step).toHaveText("在线备份");
  await expect(page.getByRole("button", { name: "取消更新" })).toHaveCount(0);

  // 服务断开、刚起来还在确认，都继续等；确认完才刷新。
  const restarting = page.getByRole("dialog", { name: "正在重启" });
  server.status = null;
  await expect(restarting).toContainText("正在切换到 9.1.0");
  await page.evaluate(() => Object.assign(window, { oldPage: true }));
  const updated = { ...IDLE, version: "9.1.0", available: null };
  server.status = { ...updated, confirming: true };
  await page.waitForTimeout(2500);
  await expect(restarting).toBeVisible();
  expect(await page.evaluate(() => "oldPage" in window)).toBe(true);
  server.status = {
    ...updated,
    last: { result: "success", from_version: "9.0.0", to_version: "9.1.0", at: 1767323100 },
  };
  await expect.poll(() => page.evaluate(() => "oldPage" in window).catch(() => true)).toBe(false);
  await expect(restarting).toHaveCount(0);
  await expect(page.getByText("从 9.0.0 更新到 9.1.0")).toBeVisible();
  await expect(page.getByText("已是最新")).toBeVisible();
});

test("新版本起不来被自动换回时，弹出失败原因和数据的去向，确认后不再弹", async ({ page }) => {
  const server = await mockUpdates(page, {
    ...IDLE,
    job: { ...JOB, phase: "restarting", cancellable: false },
  });
  await page.goto("/#/wall");
  await expect(page.getByRole("dialog", { name: "正在重启" })).toBeVisible();
  server.status = {
    ...IDLE,
    last: {
      result: "rolled_back",
      from_version: "9.0.0",
      to_version: "9.1.0",
      at: 1767323100,
      reason: "新版本启动后退出（退出码 1）：ImportError: missing",
      backup: "backups/pre-upgrade-9.0.0",
      failed_state: "live.failed-9.1.0",
    },
  };
  const failed = page.getByRole("dialog", { name: "更新失败，已换回原来的版本" });
  await expect(failed).toContainText("ImportError: missing");
  await expect(failed).toContainText("live.failed-9.1.0");
  await failed.getByRole("button", { name: "知道了" }).click();
  await expect(failed).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("navigation", { name: "主导航" })).toBeVisible();
  await page.goto("/#/settings?section=system");
  await expect(page.getByText(/更新到 9\.1\.0 失败，已换回 9\.0\.0/)).toBeVisible();
  await expect(failed).toHaveCount(0);
});

test("不能在应用内更新的版本只给出更新镜像的办法", async ({ page }) => {
  await mockUpdates(page, {
    ...IDLE,
    available: {
      ...RELEASE,
      requires_full_upgrade: true,
      full_upgrade_reason: "需要 9.1.0 或更高版本的底座",
    },
  });
  await page.goto("/#/settings?section=system");
  const release = page.getByRole("region", { name: "新版本 9.1.0" });
  await expect(release).toContainText("需要 9.1.0 或更高版本的底座");
  await expect(release).toContainText("docker compose pull");
  await expect(release).not.toContainText("需下载");
  await expect(release.getByRole("button")).toHaveCount(0);
});
