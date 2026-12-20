#!/usr/bin/env node
// 由后端接口文档生成前端类型：
//   npm run gen:api     导出 src/api/openapi.json，再生成 src/api/schema.ts
//   npm run check:api   生成到临时目录，与仓库里的两份文件比对，不一致就失败
//
// 导出用 scripts/export_openapi.py（演示模式、临时状态目录，输出按键排序），
// 同一份后端代码每次生成的结果完全相同。Python 解释器取环境变量 PYTHON；
// 没有设置时用项目根目录的 .venv（uv sync 建的，CI 也是），再没有就用 PATH 里的 python3。
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const frontend = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const root = resolve(frontend, "..");
const outputs = {
  json: join(frontend, "src", "api", "openapi.json"),
  types: join(frontend, "src", "api", "schema.ts"),
};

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

function generate(target) {
  run(python(), [join(root, "scripts", "export_openapi.py"), target.json]);
  // 不让带默认值的字段变成必填：请求体里这些字段可以不发，服务端按默认值处理。
  run(process.execPath, [
    join(frontend, "node_modules", "openapi-typescript", "bin", "cli.js"),
    target.json,
    "--default-non-nullable",
    "false",
    "--output",
    target.types,
  ]);
}

function check() {
  const scratch = mkdtempSync(join(tmpdir(), "hoshi-api-"));
  try {
    const fresh = { json: join(scratch, "openapi.json"), types: join(scratch, "schema.ts") };
    generate(fresh);
    const stale = Object.keys(outputs).filter(
      (key) => !existsSync(outputs[key]) || readText(outputs[key]) !== readText(fresh[key]),
    );
    if (stale.length) {
      throw new Failed(
        "接口类型已过期：" +
          stale.map((key) => relative(root, outputs[key])).join("、") +
          " 与后端当前的接口文档不一致。\n请在 frontend 目录运行 npm run gen:api，并提交生成的文件。",
      );
    }
    console.log("接口类型与后端接口文档一致。");
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

try {
  if (process.argv.includes("--check")) check();
  else generate(outputs);
} catch (error) {
  if (!(error instanceof Failed)) throw error;
  console.error("\n" + error.message);
  process.exitCode = 1;
}
