"""让正在运行的服务优雅退出，并用约定的退出码请引导器换槽。"""

import os
import sys
import threading
import time

from .layout import EXIT_RESTART

#: 等连接和后台任务收尾的时间，和容器停止时的宽限期一致。
GRACE = 40

_server = None
_requested = threading.Event()


def bind(server):
    """登记当前进程的 Uvicorn 服务，由 backend/server.py 在开始监听前调用。"""
    global _server
    _server = server


def request():
    """请求重启：不再接新连接，等手头的请求和后台任务收尾。立即返回。"""
    if _server is None:
        raise RuntimeError("当前进程不是由 backend.server 启动的")
    _requested.set()
    _server.should_exit = True
    threading.Thread(target=_enforce, name="restart-deadline", daemon=True).start()


def _enforce():
    # 引导器不会替这次退出计时。连接迟迟不断开时先放弃等待，再不行就直接结束。
    time.sleep(GRACE)
    _server.force_exit = True
    time.sleep(10)
    os._exit(EXIT_RESTART)


def exit_if_requested():
    if _requested.is_set():
        sys.exit(EXIT_RESTART)
