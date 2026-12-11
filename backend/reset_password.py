"""Forget the password chosen in the web settings. Run on the host, with the app stopped.

The next start accepts ANIMEBD_ADMIN_PASSWORD again and every browser has to sign in.
"""

import argparse
import os
import sys
from pathlib import Path

from .db import library_path
from .storage import Storage


def reset(folder):
    store = Storage(Path(folder))
    try:
        with store.tx() as run:
            changed = run("DELETE FROM admin_password").rowcount
            run("DELETE FROM browser_sessions")
            run("DELETE FROM known_devices")
        return bool(changed)
    finally:
        store.engine.dispose()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", default=os.environ.get("ANIMEBD_MODE", "demo"))
    args = ap.parse_args()
    folder = Path(os.environ.get("ANIMEBD_STATE") or ".state") / args.mode
    if not library_path(folder).is_file():
        sys.exit(f"没有找到数据库：{folder}")
    changed = reset(folder)
    print(
        "已清除网页中设置的密码，所有登录与已记录设备已失效。"
        if changed
        else "网页中没有设置过密码，已清除现有登录会话与已记录设备。"
    )
    if not os.environ.get("ANIMEBD_ADMIN_PASSWORD"):
        print("请先设置 ANIMEBD_ADMIN_PASSWORD，再启动应用。")


if __name__ == "__main__":
    main()
