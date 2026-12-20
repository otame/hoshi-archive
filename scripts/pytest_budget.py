"""Compare the current pytest collection with the target commit, without running tests."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

INITIAL_BUDGET = 1200


def measure(root, *, isolated=False):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    python = sys.executable
    if isolated:
        # 新版本可能已经移除了基线测试要导入的包。只在解压目录内同步依赖。
        venv = root / ".venv"
        env["UV_PROJECT_ENVIRONMENT"] = env["VIRTUAL_ENV"] = str(venv)
        subprocess.run(["uv", "sync", "--locked", "--quiet"], cwd=root, env=env, check=True)
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    started = time.monotonic()
    result = subprocess.run(
        [python, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
        cwd=root, stdout=subprocess.PIPE, text=True, encoding="utf-8",
        env=env,
    )
    count = re.search(r"^(\d+) tests? collected\b", result.stdout, re.MULTILINE)
    if result.returncode or not count:
        print(result.stdout, file=sys.stderr)
        raise SystemExit("pytest 收集失败，无法比较预算")
    lines = sum(len(p.read_bytes().splitlines()) for p in (root / "tests").rglob("*.py"))
    return int(count[1]), lines, time.monotonic() - started


def check(growth, pr):
    if growth <= 3:
        return
    if not re.search(r"^pytest 新增理由[:：][ \t]*\S", pr.get("body") or "", re.MULTILINE):
        raise SystemExit("请在 PR 正文单独一行写明「pytest 新增理由：…」")
    if growth > 10 and not any(label["name"] == "pytest-budget-approved" for label in pr["labels"]):
        raise SystemExit("净增超过 10 条，请维护者审核并添加 pytest-budget-approved 标签")


def main():
    root = Path(__file__).resolve().parents[1]
    event = os.getenv("GITHUB_EVENT_PATH")
    pr = json.loads(Path(event).read_text(encoding="utf-8"))["pull_request"] if event else None
    base = pr["base"]["sha"] if pr else (sys.argv[1] if len(sys.argv) > 1 else "origin/main")
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / "base.zip"
        subprocess.run(
            ["git", "archive", "--format=zip", "-o", archive, "--", base],
            cwd=root, check=True, env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"},
        )
        with zipfile.ZipFile(archive) as src:
            src.extractall(folder)
        baseline = Path(folder)
        changed = (baseline / "uv.lock").read_bytes() != (root / "uv.lock").read_bytes()
        before, old_lines, old_time = measure(baseline, isolated=changed)
    after, lines, elapsed = measure(root)
    growth = after - before
    report = (
        f"pytest 收集 {before} → {after} 条（{growth:+}），"
        f"测试源码 {old_lines} → {lines} 行（{lines - old_lines:+}），"
        f"收集耗时 {old_time:.1f} → {elapsed:.1f} 秒"
    )
    print(report)
    warning = ""
    if after > INITIAL_BUDGET:
        warning = f"当前总数 {after} 条，超过初始预算 {INITIAL_BUDGET} 条，请复核累积增量。"
        print(f"::warning::{warning}" if pr else warning)
    if pr:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(report, file=summary)
            if warning:
                print(f"\n**{warning}**", file=summary)
        if growth > 0:
            print(f"::notice::{report}")
        check(growth, pr)


if __name__ == "__main__":
    main()
