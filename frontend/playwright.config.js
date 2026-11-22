import { defineConfig } from "@playwright/test";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
const root = fileURLToPath(new URL("../", import.meta.url));
const python = path.join(
  root,
  ".venv",
  process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
);
const port = process.env.ANIMEBD_E2E_PORT || "18879";
const chrome = "C:/Program Files/Google/Chrome/Application/chrome.exe";
export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  timeout: 90000,
  expect: { timeout: 20000 },
  use: {
    baseURL: "http://127.0.0.1:" + port,
    viewport: { width: 1440, height: 960 },
    launchOptions: {
      executablePath:
        process.env.CHROME_PATH || (existsSync(chrome) ? chrome : undefined),
    },
    trace: "retain-on-failure",
  },
  webServer: {
    cwd: root,
    command:
      '"' +
      (existsSync(python) ? python : "python") +
      '" -m scripts.e2e_server',
    url: "http://127.0.0.1:" + port + "/api/health",
    reuseExistingServer: false,
    timeout: 45000,
  },
});
