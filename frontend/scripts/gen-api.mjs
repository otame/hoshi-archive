#!/usr/bin/env node
// 由后端接口文档生成前端类型：
//   npm run gen:api     生成 src/api/schema.ts
//   npm run check:api   重新生成一份，与仓库里的 schema.ts 比对，不一致就失败
//
// 仓库里只留 schema.ts。接口文档本身（OpenAPI JSON）是中间产物，每次导出到临时目录、
// 用完就删；要看的话运行 python scripts/export_openapi.py <文件>，或打开服务的 /openapi.json。
//
// 导出用 scripts/export_openapi.py（离线测试环境、临时状态目录，输出按键排序），
// 同一份后端代码每次生成的结果完全相同。Python 解释器取环境变量 PYTHON；
// 没有设置时用项目根目录的 .venv（uv sync 建的，CI 也是），再没有就用 PATH 里的 python3。
import { spawnSync } from "node:child_process";
import { copyFileSync, existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const frontend = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const root = resolve(frontend, "..");
const committed = join(frontend, "src", "api", "schema.ts");

function python() {
  if (process.env.PYTHON) return process.env.PYTHON;
  const venv =
    process.platform === "win32"
      ? join(root, ".venv", "Scripts", "python.exe")
      : join(root, ".venv", "bin", "python");
  return existsSync(venv) ? venv : "python3";
}

class Failed extends Error {}

// 生成的文件一律是 LF；Windows 上 Git 默认 core.autocrlf=true，检出的副本会变成 CRLF。
// 比对前统一换行，只看内容是否一致。
function readText(path) {
  return readFileSync(path, "utf8").replace(/\r\n/g, "\n");
}

function run(command, args) {
  const result = spawnSync(command, args, { cwd: frontend, stdio: "inherit" });
  if (result.error) throw new Failed(`无法运行 ${command}：${result.error.message}`);
  if (result.status !== 0) throw new Failed(`${command} 退出码 ${result.status ?? "未知"}`);
}

/** 在临时目录里导出接口文档并生成类型，把生成的类型文件交给 use，之后清理。 */
function generated(use) {
  const scratch = mkdtempSync(join(tmpdir(), "hoshi-api-"));
  try {
    const document = join(scratch, "openapi.json");
    const types = join(scratch, "schema.ts");
    run(python(), [join(root, "scripts", "export_openapi.py"), document]);
    // 不让带默认值的字段变成必填：请求体里这些字段可以不发，服务端按默认值处理。
    run(process.execPath, [
      join(frontend, "node_modules", "openapi-typescript", "bin", "cli.js"),
      document,
      "--default-non-nullable",
      "false",
      "--output",
      types,
    ]);
    return use(types);
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

function check() {
  generated((fresh) => {
    if (!existsSync(committed) || readText(committed) !== readText(fresh)) {
      throw new Failed(
        `接口类型已过期：${relative(root, committed)} 与后端当前的接口文档不一致。\n` +
          "请在 frontend 目录运行 npm run gen:api，并提交生成的文件。",
      );
    }
    console.log("接口类型与后端接口文档一致。");
  });
}

try {
  if (process.argv.includes("--check")) check();
  else generated((fresh) => copyFileSync(fresh, committed));
} catch (error) {
  if (!(error instanceof Failed)) throw error;
  console.error("\n" + error.message);
  process.exitCode = 1;
}
