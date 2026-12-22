import { test as base, type Page, type TestInfo } from "@playwright/test";
import { spawn, type ChildProcess } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export * from "@playwright/test";

// 每个用例文件拿到一台全新的演示后端（各自的临时数据目录），文件之间不共享片单、设置和演示时钟，
// 所以多个 worker 可以并行，结果也不取决于哪些文件先在同一台后端上跑过。
// 同一文件里的用例仍按顺序共用这一台，和以前一样可以接着上一条的状态往下测。
//
// 端口：第 i 个 worker 用 ANIMEBD_E2E_PORT + 2i 跑虚构条目，+1 跑 TRIGGER 作品；
// 只开一个 worker 时与原来的 18879 / 18880 相同。

export type Pack = "fixtures" | "showcase";

/** 片库默认是海报墙。检查列表卡片（就绪进度、下载进度、暂停、删除）的用例，
 *  在打开片库之前先调它，把「看法」记成列表，和用户点右上角的开关一样。 */
export async function libraryAsList(page: Page) {
  const remember = () => localStorage.setItem("hoshi:library-view", "list");
  await page.addInitScript(remember);
  if (page.url().startsWith("http")) await page.evaluate(remember);
}

const root = fileURLToPath(new URL("../../", import.meta.url));
const venvPython = path.join(
  root,
  ".venv",
  process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
);
const python = process.env.PYTHON || (existsSync(venvPython) ? venvPython : "python");
const firstPort = Number(process.env.ANIMEBD_E2E_PORT || "18879");

async function healthy(url: string) {
  try {
    const reply = await fetch(url + "/api/health", { signal: AbortSignal.timeout(1000) });
    return reply.ok;
  } catch {
    return false;
  }
}

class Backend {
  readonly url: string;
  log = "";
  private process?: ChildProcess;
  private group?: string;

  constructor(
    private readonly pack: Pack,
    private readonly port: number,
  ) {
    this.url = "http://127.0.0.1:" + port;
  }

  // 换了用例文件（或 --repeat-each 的下一轮）就重启一台，数据目录随旧进程一起删掉。
  async serve(group: string) {
    if (this.process && this.group === group) return this.url;
    await this.stop();
    if (await healthy(this.url))
      throw new Error(
        this.url + " 已被别的进程占用；用 ANIMEBD_E2E_PORT 换一个起始端口（每个 worker 占两个）",
      );
    this.log = "";
    let failure: Error | undefined;
    const child = spawn(python, ["-m", "scripts.e2e_server"], {
      cwd: root,
      env: {
        ...process.env,
        ANIMEBD_E2E_PORT: String(this.port),
        ANIMEBD_E2E_PACK: this.pack,
      },
      stdio: ["ignore", "pipe", "pipe"],
    });
    const record = (chunk: Buffer) => {
      this.log = (this.log + chunk.toString()).slice(-50_000);
    };
    child.stdout!.on("data", record);
    child.stderr!.on("data", record);
    child.once("error", (error) => (failure = error));
    this.process = child;
    this.group = group;
    const deadline = Date.now() + 45_000;
    while (!(await healthy(this.url))) {
      if (failure || child.exitCode !== null || child.signalCode !== null) {
        this.process = undefined;
        throw new Error("演示后端（" + this.pack + "）没能启动：" + (failure ?? "") + "\n" + this.log);
      }
      if (Date.now() > deadline) {
        await this.stop();
        throw new Error("演示后端（" + this.pack + "）45 秒内没有就绪：\n" + this.log);
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    return this.url;
  }

  async stop() {
    const child = this.process;
    this.process = undefined;
    this.group = undefined;
    if (!child || child.exitCode !== null || child.signalCode !== null) return;
    const exited = new Promise((resolve) => child.once("exit", resolve));
    child.kill("SIGTERM");
    // 正常几百毫秒内退出；万一卡在关闭连接上，也不让它拖住下一个文件。
    const force = setTimeout(() => child.kill("SIGKILL"), 5_000);
    await exited;
    clearTimeout(force);
  }

  // worker 被直接结束时来不及走 stop()，至少别把后端留在端口上。
  kill() {
    this.process?.kill("SIGKILL");
  }
}

async function attachLog(testInfo: TestInfo, backend: Backend) {
  if (testInfo.status !== testInfo.expectedStatus && backend.log)
    await testInfo.attach("backend.log", { body: backend.log, contentType: "text/plain" });
}

export const test = base.extend<{ pack: Pack }, { backends: Record<Pack, Backend> }>({
  // test.use({ pack: "showcase" }) 换成人们在演示模式里看到的 TRIGGER 作品。
  pack: ["fixtures", { option: true }],
  backends: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide, workerInfo) => {
      const port = firstPort + 2 * workerInfo.parallelIndex;
      const backends = {
        fixtures: new Backend("fixtures", port),
        showcase: new Backend("showcase", port + 1),
      };
      const kill = () => Object.values(backends).forEach((backend) => backend.kill());
      process.once("exit", kill);
      await provide(backends);
      process.off("exit", kill);
      await Promise.all(Object.values(backends).map((backend) => backend.stop()));
    },
    { scope: "worker" },
  ],
  // 第二个参数不叫 use，免得 react-hooks 规则把它当成 React 的 use()。
  baseURL: async ({ backends, pack }, provide, testInfo) => {
    const backend = backends[pack];
    await provide(await backend.serve(testInfo.file + "#" + testInfo.repeatEachIndex));
    await attachLog(testInfo, backend);
  },
  // 页面的轮询不会随用例一起停下。用例跑完时可能还有请求停在 page.route 的处理函数里，
  // 上下文一关，route.fetch() 拿到的响应随之作废，已经通过的用例会因此失败。
  // 所以关页面前先撤掉所有 route，只忽略这时还没处理完的请求；用例进行中抛出的错误照常算失败。
  page: async ({ page }, provide) => {
    await provide(page);
    await page.unrouteAll({ behavior: "ignoreErrors" });
  },
});
