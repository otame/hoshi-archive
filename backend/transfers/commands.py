"""下载器指令按任务串行。先取任务锁，再短暂读取片单；不能持有 guard 等待指令。"""

import threading
from contextlib import ExitStack, contextmanager
from weakref import WeakValueDictionary

from .store import db
from .torrents import TransferError


class CommandLocks:
    def __init__(self):
        self._guard = threading.Lock()
        self._locks = WeakValueDictionary()

    def lock(self, key):
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = threading.RLock()
            return lock


@contextmanager
def command(library, *transfer_ids):
    """多任务操作按相同顺序获取锁，完成后不保留已删除任务的锁对象。"""
    with ExitStack() as stack:
        for ident in sorted(set(transfer_ids)):
            stack.enter_context(library.download_commands.lock(ident))
        yield


@contextmanager
def publication_slot(library, cid):
    """发布和移除错片互斥。双方均不等待，避免拿着 work 或下载任务锁互等。"""
    lock = library.download_commands.lock(("publication", cid))
    acquired = lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


# 添加关联的入口只拿到下载库连接，不能在写事务里等指令锁。下载 ID 是全局 UUID。
_protected = set()
_guard = threading.Lock()


def require_linkable(conn, ident):
    from .cloud_jobs import LOCKED

    with _guard:
        if ident in _protected:
            raise TransferError("CONTROL_PENDING", "正在处理这条下载，请稍后再添加关联", 409)
    job = conn.execute("SELECT phase FROM cloud_jobs WHERE transfer_id=?", (ident,)).fetchone()
    if job and job[0] in LOCKED:
        raise TransferError("CLOUD_BUSY", "正在交接文件或等待 qB 校验，请稍后重试", 409)


@contextmanager
def protect_links(library, *transfer_ids):
    """独占判断到远端操作确认期间禁止新增关联。进入时已取得相应任务锁。"""
    with _guard:
        _protected.update(transfer_ids)
    try:
        # 已通过 require_linkable 的写者先提交，随后重读归属。网络期间不占用写事务。
        with db(library.folder, library.default["mode"]) as con:
            con.execute("BEGIN IMMEDIATE")
        yield
    finally:
        with _guard:
            _protected.difference_update(transfer_ids)
