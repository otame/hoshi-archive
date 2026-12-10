"""打开 SQLite 的唯一入口：连接参数、状态文件夹里的数据库路径和辅助库的结构迁移。

每个状态文件夹（ANIMEBD_STATE/<showcase|demo|live>，见 backend/app.py 的 create_app）
里有这些数据库，都在 WAL 模式下运行：

library.sqlite3 —— backend/storage.py
    片单（collections）与整理方案、设置（含网页设置的管理员密码）、登录会话与已记录设备、
    审计日志、追番订阅与 RSS 条目、保留的下载、洗版监视。
catalog.sqlite3 —— backend/catalog/common.py（db_at）
    番剧目录：Bangumi 年度卡片与元数据缓存、条目对照决定、手动指定的来源与封面/Logo、
    社区数据、目录刷新计划。
plex.sqlite3 —— backend/plex.py
    Plex 媒体库索引、码流判定缓存、观看进度。
transfer.sqlite3 / transfer-demo.sqlite3 —— backend/transfers/store.py
    下载任务、搜索结果、任务与片单的关联；演示模式（模拟下载器）用 transfer-demo。
media/operations.sqlite3 —— backend/media/subtitles.py（database），backend/media/ledger.py 等读写
    整理与发布账本：字幕池、已发布文件、各集版本、替换与回滚记录、字体等。

backend/media 等模块还会用 :func:`readonly_library` 只读 library.sqlite3。

另有随程序发布的只读库 backend/catalog/data/bangumi.sqlite3（backend/catalog/archive.py），
以 immutable 方式打开，不在状态文件夹里，也不需要备份。

两种迁移方式（暂不合并，把已有安装转换过去不在当前范围内）：

* library.sqlite3 用 SQLAlchemy 引擎 + Alembic（backend/migrations），每次启动执行
  ``upgrade head``。它是核心库，有外键约束，结构变更多且可能要重建表，需要可审阅、
  有序号的迁移脚本，修订号记在 alembic_version 表里。
* 其余辅助库用原生 sqlite3 + :func:`migrate_schema`，版本记在 ``PRAGMA user_version``。
  它们各属一个模块，在热路径上按次打开、用完就关；结构是 ``CREATE TABLE IF NOT EXISTS``
  基线加少量只增不改的步骤。每次打开只需读一次 user_version，不必为每个连接加载
  SQLAlchemy/Alembic。

连接约定（:func:`connect`）：``busy_timeout`` 与 ``timeout`` 一致，打开 ``foreign_keys``
（只有 library.sqlite3 有外键约束，辅助库里它不起作用）；
需要按列名取值的调用方用 :class:`sqlite3.Row`。可写库的 WAL 由结构初始化设置
（Storage 启动时、:func:`migrate_schema` 建库或升级时），这里不重复设置。
"""

import sqlite3
import threading
import time
from contextlib import closing, contextmanager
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


def configure(conn, timeout=DEFAULT_TIMEOUT):
    """给一个新连接设置统一的 PRAGMA；SQLAlchemy 的 connect 事件也用它。"""
    conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    conn.execute("PRAGMA foreign_keys=ON")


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
        configure(conn, timeout)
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
