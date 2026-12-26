"""导出接口文档（OpenAPI JSON），供前端生成类型。

用法（在项目根目录）：
  python scripts/export_openapi.py openapi.json   # 前端的 npm run gen:api 会导出到临时目录
  python scripts/export_openapi.py            # 不给文件名时写到标准输出

用离线测试环境（mode="demo"）、不启动后台任务、临时状态目录构建应用，不读部署用的 ANIMEBD_* 环境变量。
输出按键排序、缩进 2、以换行结尾：同一份代码每次导出的内容完全相同。
只保留 /api/ 下的接口：根路径 / 只在还没构建前端时出现（提示先构建），不属于接口。
"""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def build_schema() -> dict:
    from backend.app import create_app

    with tempfile.TemporaryDirectory(
        prefix="hoshi-openapi-", ignore_cleanup_errors=True
    ) as state:
        app = create_app(Path(state), mode="demo", start_worker=False)
        schema = app.openapi()
    schema["paths"] = {
        path: item for path, item in schema["paths"].items() if path.startswith("/api/")
    }
    return schema


def render(schema: dict) -> str:
    return json.dumps(schema, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) > 2:
        print("用法：python scripts/export_openapi.py [输出文件]", file=sys.stderr)
        return 2
    for key in list(os.environ):
        if key.startswith("ANIMEBD_"):
            del os.environ[key]
    text = render(build_schema())
    if len(argv) == 2:
        target = Path(argv[1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.buffer.write(text.encode("utf-8"))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
