import { defineConfig } from "@playwright/test";
import { existsSync } from "node:fs";
const chrome = "C:/Program Files/Google/Chrome/Application/chrome.exe";
export default defineConfig({
  testDir: "./e2e",
  // 每个用例文件有自己的演示后端（见 e2e/fixtures.ts），文件之间可以并行；文件内仍按顺序跑。
  // worker 数用 Playwright 的默认值（一半核数），CI 在命令行里另行指定。
  timeout: 90000,
  expect: { timeout: 20000 },
  use: {
    // baseURL 由 e2e/fixtures.ts 按 worker 和用例文件给出，这里不要再设。
    viewport: { width: 1440, height: 960 },
    launchOptions: {
      executablePath:
        process.env.CHROME_PATH || (existsSync(chrome) ? chrome : undefined),
    },
    trace: "retain-on-failure",
  },
});
