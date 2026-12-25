import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL

from .db import configure, library_path

# library.sqlite3 的连接超时（秒），busy_timeout 与之一致。
TIMEOUT = 15


def utcnow():
    return datetime.now(UTC).isoformat(timespec="seconds")


def dump(value):
    """写进数据库的 JSON 文本：键排好序、不留空白，同样的值总是同样的文本。"""
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    )


def fingerprint(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def json_dict(raw):
    """数据库里的一格 JSON 读成 dict；空的、坏的、不是对象的都当成空 dict。"""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def json_optional(raw, default=None):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def needs_preview(collection):
    """现在入库要不要先确认：片单开了「入库前预览」，或者有下载要求了一次性预览。"""
    return bool(
        (collection.get("policy") or {}).get("preview")
        or (collection.get("decisions") or {}).get("preview_once")
    )


def entry_mode(collection):
    """这张片单实际生效的入库方式，下载接口和片单页都给用户看这一份。"""
    preview = needs_preview(collection)
    return {
        "preview": preview,
        "once": preview and not (collection.get("policy") or {}).get("preview"),
    }


def media_choices(decisions):
    """影响整理结果的决定。一次性预览只管什么时候写入，音轨备注只供查看，都不改变计划本身。"""
    return {k: v for k, v in decisions.items() if k not in ("preview_once", "audio_notes")}


def owner_scope_label(work, targets):
    """Derive a stable season-level scope label that survives airing episode appends."""
    if work.get("kind") == "movie":
        return "movie"
    seasons = sorted(
        {
            int(t["season"])
            for t in targets
            if isinstance(t, dict) and t.get("season") is not None
        }
    )
    if len(seasons) == 1:
        season = seasons[0]
        episodes = [
            int(t["episode"])
            for t in targets
            if isinstance(t, dict)
            and t.get("season") == season
            and t.get("episode") is not None
        ]
        if episodes and min(episodes) > 1:
            return f"S{season:02d}:from-{min(episodes):02d}"
        return f"S{season:02d}"
    if seasons:
        return ",".join(f"S{s:02d}" for s in seasons)
    keys = sorted(
        {str(t["key"]) for t in targets if isinstance(t, dict) and t.get("key")}
    )
    return ",".join(keys) or "unknown"


def compute_collection_identity(library_root, work, ordering, targets, policy):
    """同一路径下相同作品、选集和偏好复用片单，整季包标志不参与区分。"""
    ref = [work["provider"], work["kind"], str(work["source_id"])]
    keys = sorted({t["key"] for t in targets})
    preferences = {k: v for k, v in policy.items() if k != "season_pack"}
    return fingerprint([str(Path(library_root).resolve()), ref, ordering, keys, preferences])


def compute_owner_key(library_root, work, ordering, targets):
    payload = [
        str(Path(library_root).resolve()),
        [work["provider"], work["kind"], str(work["source_id"])],
        str(ordering),
        owner_scope_label(work, targets),
    ]
    return fingerprint(payload)


class Storage:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.path = library_path(folder)
        self.engine = create_engine(
            URL.create("sqlite", database=str(self.path)),
            connect_args={"timeout": TIMEOUT, "check_same_thread": False},
        )

        @event.listens_for(self.engine, "connect")
        def setup(db: Connection, _record):
            configure(db, TIMEOUT)

        config = Config()
        config.set_main_option(
            "script_location", str(Path(__file__).with_name("migrations"))
        )
        with self.engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

    @contextmanager
    def tx(self, *, immediate=True):
        with self.engine.begin() as conn:
            if immediate:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            yield conn.exec_driver_sql

    def one(self, sql, args=()):
        with self.engine.connect() as conn:
            return conn.exec_driver_sql(sql, args).mappings().first()

    def all(self, sql, args=()):
        with self.engine.connect() as conn:
            return conn.exec_driver_sql(sql, args).mappings().all()
