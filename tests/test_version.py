import json
from pathlib import Path

import backend

ROOT = Path(__file__).resolve().parents[1]


def test_frontend_package_version_matches_the_app_version():
    # 群晖套件按 frontend/package.json 定版本号，镜像标签和备份清单按 backend.__version__，
    # 发布检查（release.yml）只比对后者，所以两处必须一起改。
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert package["version"] == backend.__version__
