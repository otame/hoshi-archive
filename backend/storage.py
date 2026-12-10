from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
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
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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


def compute_owner_key(library_root, work, ordering, targets):
    payload = [
        str(Path(library_root).resolve()),
        [work["provider"], work["kind"], str(work["source_id"])],
        str(ordering),
        owner_scope_label(work, targets),
    ]
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


class Storage:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            URL.create("sqlite", database=str(library_path(folder))),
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
