"""Forget the password chosen in the web settings. Run on the host, with the app stopped.

The next start accepts ANIMEBD_ADMIN_PASSWORD again and every browser has to sign in;
access tokens are revoked too.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import __version__
from .db import library_path
from .selfupdate.layout import Layout, active_version, child_env
from .storage import Storage


def reset(folder):
    store = Storage(Path(folder))
    try:
        with store.tx() as run:
            changed = run("DELETE FROM admin_password").rowcount
            run("DELETE FROM browser_sessions")
            run("DELETE FROM known_devices")
            run("DELETE FROM access_tokens")
        return bool(changed)
    finally:
        store.engine.dispose()


def _run_active(state):
    """数据已由应用内更新的版本升级过时，换用那个版本的代码：镜像自带的旧代码打不开更新的数据库。"""
    version = active_version(state, __version__)
    if version == __version__:
        return
    slot = Layout(state).slot(version)
    base = Path(__file__).resolve().parents[1]
    env = {**child_env(os.environ, base, slot), "ANIMEBD_STATE": str(state)}
    command = [sys.executable, "-m", "backend.reset_password", *sys.argv[1:]]
    sys.exit(subprocess.run(command, cwd=slot / "app", env=env).returncode)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    # 数据一直在 <状态目录>/live，不再跟着 ANIMEBD_MODE 走。这个参数只为旧脚本里的
    # --mode live 留着。
    ap.add_argument("--mode", default="live", help=argparse.SUPPRESS)
    args = ap.parse_args()
    state = Path(os.environ.get("ANIMEBD_STATE") or ".state").resolve()
    folder = state / args.mode
    if not library_path(folder).is_file():
        sys.exit(f"没有找到数据库：{folder}")
    _run_active(state)
    changed = reset(folder)
    print(
        "已清除网页中设置的密码，所有登录、已记录设备与访问令牌已失效。"
        if changed
        else "网页中没有设置过密码，已清除现有登录会话、已记录设备与访问令牌。"
    )
    if not os.environ.get("ANIMEBD_ADMIN_PASSWORD"):
        print("请先设置 ANIMEBD_ADMIN_PASSWORD，再启动应用。")


if __name__ == "__main__":
    main()
