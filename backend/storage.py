from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from sqlite3 import Connection

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Storage:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            URL.create("sqlite", database=str(folder / "library.sqlite3")),
            connect_args={"timeout": 15, "check_same_thread": False},
        )

        @event.listens_for(self.engine, "connect")
        def setup(db: Connection, _record):
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=15000")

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
