"""打开 SQLite 的唯一入口：连接参数、状态文件夹里的数据库路径和辅助库的结构迁移。

每个状态文件夹（ANIMEBD_STATE/<showcase|demo|live>，见 backend/app.py 的 create_app）
里有这些数据库，都在 WAL 模式下运行：

library.sqlite3 —— backend/storage.py
    片单（collections）与整理方案、设置（含网页设置的管理员密码）、登录会话与已记录设备、
    审计日志、追番订阅与 RSS 条目、保留的下载、洗版监视、海报墙条目的本地收藏。
catalog.sqlite3 —— backend/catalog/common.py（db_at）
    番剧目录：Bangumi 年度卡片与元数据缓存、条目对照决定、手动指定的来源与封面/Logo、
    社区数据、目录刷新计划。
plex.sqlite3 —— backend/plex/store.py
    Plex 媒体库索引、码流判定缓存、观看进度。
transfer.sqlite3 / transfer-demo.sqlite3 —— backend/transfers/store.py
    下载任务、搜索结果、任务与片单的关联；演示模式（模拟下载器）用 transfer-demo。
media/operations.sqlite3 —— backend/media/subtitles.py（database），backend/media/ledger.py 等读写
    整理与发布账本：字幕池、已发布文件、各集版本、替换与回滚记录、字体、暂存任务、
    确认过的入库计划等。

backend/media 等模块还会用 :func:`readonly_library` 只读 library.sqlite3。

另有随程序发布的只读库 backend/catalog/data/bangumi.sqlite3（backend/catalog/archive.py），
以 immutable 方式打开，不在状态文件夹里，也不需要备份。

两种迁移方式（暂不合并，把已有安装转换过去不在当前范围内）：

* library.sqlite3 用 SQLAlchemy 引擎 + Alembic（backend/migrations），每次启动执行
  ``upgrade head``。它是核心库，有外键约束，结构变更多且可能要重建表，需要可审阅、
  有序号的迁移脚本，修订号记在 alembic_version 表里。
* 其余辅助库用原生 sqlite3 + :func:`migrate_schema`，版本记在 ``PRAGMA user_version``。
  它们各属一个模块，结构是 ``CREATE TABLE IF NOT EXISTS`` 基线加少量只增不改的步骤。
  每次打开只需读一次 user_version，不必为每个连接加载 SQLAlchemy/Alembic。
  media/operations、transfer、catalog 三个库在热路径上按次做事务（:func:`transaction`），
  连接按线程复用，不再每次新开新关；plex.sqlite3 用得少，仍按次打开再关闭。

连接约定（:func:`connect`）：``busy_timeout`` 与 ``timeout`` 一致，打开 ``foreign_keys``
（只有 library.sqlite3 有外键约束，辅助库里它不起作用）；
需要按列名取值的调用方用 :class:`sqlite3.Row`。可写库的 WAL 由结构初始化设置
（Storage 启动时、:func:`migrate_schema` 建库或升级时），这里不重复设置。
"""

import itertools
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing, contextmanager, suppress
from pathlib import Path

DEFAULT_TIMEOUT = 5.0

LIBRARY = "library.sqlite3"
CATALOG = "catalog.sqlite3"
PLEX = "plex.sqlite3"
TRANSFER = "transfer.sqlite3"
TRANSFER_DEMO = "transfer-demo.sqlite3"
OPERATIONS = "media/operations.sqlite3"

# 状态文件夹里所有已知的数据库，相对路径。
STATE_DATABASES = (LIBRARY, CATALOG, PLEX, TRANSFER, TRANSFER_DEMO, OPERATIONS)


def library_path(folder):
    return Path(folder) / LIBRARY


def catalog_path(folder):
    return Path(folder) / CATALOG


def plex_path(folder):
    return Path(folder) / PLEX


def transfer_path(folder, mode="demo"):
    return Path(folder) / (TRANSFER_DEMO if mode == "demo" else TRANSFER)


def operations_path(folder):
    return Path(folder) / OPERATIONS


# --- 连接 --------------------------------------------------------------------


def configure(conn, timeout=DEFAULT_TIMEOUT, *, readonly=False):
    """给一个新连接设置统一的 PRAGMA；SQLAlchemy 的 connect 事件也用它。"""
    conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    if not readonly:
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA journal_size_limit=67108864")


def connect(
    path,
    *,
    readonly=False,
    immutable=False,
    timeout=DEFAULT_TIMEOUT,
    row_factory=sqlite3.Row,
    check_same_thread=True,
):
    """打开一个 SQLite 文件。

    readonly：以 ``mode=ro`` 打开，文件不存在时抛出 sqlite3.OperationalError，不会新建。
    immutable：只读且声明文件不会变化（随程序发布的数据），不加锁也不读 WAL。
    可写打开时文件不存在会新建，和 sqlite3.connect 一样。
    row_factory：默认 sqlite3.Row；按位置解包的调用方传 None 得到元组。
    """
    if readonly or immutable:
        query = "?mode=ro&immutable=1" if immutable else "?mode=ro"
        conn = sqlite3.connect(
            Path(path).resolve().as_uri() + query,
            uri=True,
            timeout=timeout,
            check_same_thread=check_same_thread,
        )
    else:
        conn = sqlite3.connect(
            path, timeout=timeout, check_same_thread=check_same_thread
        )
    try:
        if row_factory is not None:
            conn.row_factory = row_factory
        configure(conn, timeout, readonly=readonly or immutable)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def readonly_library(data_dir, *, timeout=DEFAULT_TIMEOUT, row_factory=sqlite3.Row):
    """只读打开状态文件夹里的 library.sqlite3，用完关闭。

    文件不存在时得到 None（不新建文件），由调用方决定这时返回什么；打开或查询出错照常抛出。
    """
    path = library_path(data_dir)
    if not path.is_file():
        yield None
        return
    with closing(
        connect(path, readonly=True, timeout=timeout, row_factory=row_factory)
    ) as conn:
        yield conn


def open_migrated(path, base_schema, migrations=None, *, base_version=1, timeout):
    """打开一个辅助库并把结构升到最新（见 migrate_schema）；出错时关闭连接再抛出。"""
    conn = connect(path, timeout=timeout)
    try:
        migrate_schema(conn, base_schema, migrations, base_version=base_version)
    except BaseException:
        conn.close()
        raise
    return conn


# --- 辅助库的事务：每个线程复用连接 ---------------------------------------------

# 每个线程最多为几个数据库文件留着空闲连接，超出时关掉最久没用的。一个状态文件夹有
# 3 个按次打开的辅助库；测试里一个进程会先后用到很多状态文件夹。
_IDLE_FILES = 8
# 同一个线程嵌套打开同一个库时会同时用到两个连接，用完都留下。
_IDLE_PER_FILE = 2


class _Idle(OrderedDict):
    """一个线程的空闲连接：{(路径, 超时): [(连接, 文件身份), ...]}，最近用过的在后面。"""

    def close_all(self):
        while self:
            _, idle = self.popitem(last=False)
            for conn, _ in idle:
                try:
                    conn.close()
                except Exception:  # 别的线程关不了（check_same_thread），交给连接自己回收。
                    pass

    def __del__(self):
        # 线程结束时它的空闲连接随之释放。
        try:
            self.close_all()
        except Exception:
            pass


_threads = threading.local()


def _idle():
    idle = getattr(_threads, "idle", None)
    if idle is None:
        idle = _threads.idle = _Idle()
    return idle


def _identity(path):
    """数据库文件现在是哪一个；文件被换掉或删掉后，旧连接不能再用。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def release_connections():
    """关掉当前线程留着的空闲连接（应用关闭时调用）。"""
    _idle().close_all()


@contextmanager
def transaction(path, base_schema, migrations=None, *, base_version=1, timeout):
    """在一个辅助库上做一次事务：正常结束时提交，抛出异常时回滚。

    调用方的写法和以前一样（块里自己 ``BEGIN IMMEDIATE``，块结束即提交），但连接不再
    每次新开新关：结束后留给同一个线程下次用。原来每次关闭最后一个连接，SQLite 都要
    把 WAL 写回主库并 fsync、删掉 WAL 文件，下次打开再建；入库时按集、按文件读写账本，
    这部分开销占了大头。提交时照常 fsync，持久性不变。

    同一个线程里嵌套打开同一个库时，里面那层拿到另一个连接，两层仍是各自的事务。
    文件被换掉或删掉（例如恢复备份）后，旧连接不再使用，重新打开并按需建库。
    """
    key = (os.path.abspath(path), timeout)
    idle = _idle()
    conn = None
    while idle.get(key):
        candidate, ident = idle[key].pop()
        if ident is not None and ident == _identity(path):
            conn = candidate
            break
        with suppress(Exception):
            candidate.close()
    if conn is None:
        conn = open_migrated(
            path, base_schema, migrations, base_version=base_version, timeout=timeout
        )
        ident = _identity(path)
    reusable = False
    try:
        yield conn
        conn.commit()
        reusable = True
    except BaseException:
        with suppress(sqlite3.Error):
            conn.rollback()
            reusable = True
        raise
    finally:
        if reusable and not conn.in_transaction:
            _put_back(idle, key, conn, ident)
        else:
            conn.close()


def _put_back(idle, key, conn, ident):
    spare = idle.setdefault(key, [])
    idle.move_to_end(key)
    if len(spare) >= _IDLE_PER_FILE:
        conn.close()
        return
    spare.append((conn, ident))
    while len(idle) > _IDLE_FILES:
        _, dropped = idle.popitem(last=False)
        for old, _ in dropped:
            with suppress(Exception):
                old.close()


# --- 数据库有没有变过 ----------------------------------------------------------

_watched = OrderedDict()  # 路径 → (连接, 文件身份, 第几个连接)
_watch_lock = threading.Lock()
_watch_serial = itertools.count()


def change_stamp(path):
    """数据库内容的变更记号：两次相同，说明中间没有任何提交，上次读到的内容仍然有效。

    用 ``PRAGMA data_version``，只看内存里的 WAL 索引，不读数据页。片库页每隔几秒把所有
    片单读一遍，回传大文件时这些页常被挤出系统缓存，每次都要等磁盘。记号来自专用的只读
    连接，应用自己的写入也算「别的连接」。先取记号再读内容，读取期间的提交会在下次发现。
    取不到时返回 None，调用方照常重新读取。
    """
    key = os.path.abspath(path)
    with _watch_lock:
        ident = _identity(key)
        conn, known, serial = _watched.get(key, (None, None, None))
        try:
            if ident is None or conn is None or known != ident:
                _drop_watch(key)
                if ident is None:
                    return None
                conn = connect(key, readonly=True, timeout=1, check_same_thread=False)
                # 新连接的计数从头算起，和旧记号没有可比性。
                serial = next(_watch_serial)
                _watched[key] = (conn, ident, serial)
            _watched.move_to_end(key)
            while len(_watched) > _IDLE_FILES:
                _drop_watch(next(iter(_watched)))
            return serial, conn.execute("PRAGMA data_version").fetchone()[0]
        except sqlite3.Error:
            _drop_watch(key)
            return None


def _drop_watch(key):
    conn = _watched.pop(key, (None,))[0]
    if conn is not None:
        with suppress(sqlite3.Error):
            conn.close()


# --- 辅助库的结构迁移（PRAGMA user_version）------------------------------------
# 原在 backend/sqlite_schema.py，那里保留了同名的转出，旧的 import 仍然可用。


_setup = threading.Lock()


def _busy(exc):
    return getattr(exc, "sqlite_errorcode", 0) & 255 in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


def table_columns(conn, table):
    return {
        row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def add_column_if_missing(conn, table, column, ddl):
    if column not in table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def migrate_schema(conn, base_schema, migrations=None, *, base_version=1):
    """把辅助库升到最新版本，在连接开始干活之前执行一次。

    base_schema 建出 base_version 的结构；migrations 是 {版本号: step(conn)}，
    按版本号依次执行，每步一个事务，完成后写入 ``PRAGMA user_version``。
    已是最新时只读一次 user_version 就返回。
    """
    steps = dict(migrations or {})
    for ver, step in steps.items():
        if not callable(step):
            raise TypeError(f"Migration step for version {ver} must be callable")
    target = max([int(base_version), *(int(v) for v in steps)])
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= target:
            return
    except sqlite3.OperationalError as exc:
        if not _busy(exc):
            raise
    with _setup:
        deadline = time.monotonic() + 20
        while True:
            try:
                current = conn.execute("PRAGMA user_version").fetchone()[0]
                if current >= target:
                    return
                # Journal mode changes cannot be made inside the schema transaction.
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
                if current < int(base_version):
                    conn.executescript(
                        "BEGIN IMMEDIATE;\n"
                        + base_schema
                        + f"\nPRAGMA user_version={int(base_version)};\nCOMMIT;"
                    )
                    current = conn.execute("PRAGMA user_version").fetchone()[0]
                for version in sorted(int(v) for v in steps):
                    if current >= version:
                        continue
                    conn.execute("BEGIN IMMEDIATE")
                    current = conn.execute("PRAGMA user_version").fetchone()[0]
                    if current >= version:
                        conn.rollback()
                        continue
                    steps[version](conn)
                    conn.execute(f"PRAGMA user_version={version}")
                    conn.commit()
                    current = version
                return
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.rollback()
                if not _busy(exc) or time.monotonic() >= deadline:
                    raise
                # A first connection in a different process may also be switching to WAL.
                time.sleep(0.03)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise


def ensure_schema(conn, schema, version=1):
    migrate_schema(conn, schema, base_version=version)
