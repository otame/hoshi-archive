import json

from alembic import op
import sqlalchemy as sa

from backend.storage import compute_owner_key

revision = "0007"
down_revision = "0006"


def _add_column_if_missing(conn, table, column, ddl):
    existing = {
        row[1]
        for row in conn.execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    }
    if column not in existing:
        conn.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))


def upgrade():
    conn = op.get_bind()
    for column, ddl in (
        ("kind", "TEXT NOT NULL DEFAULT 'archive'"),
        ("lifecycle", "TEXT NOT NULL DEFAULT 'collecting'"),
        ("target_mode", "TEXT NOT NULL DEFAULT 'frozen'"),
        ("upgrade", "TEXT NOT NULL DEFAULT '{}'"),
        ("owner_key", "TEXT"),
    ):
        _add_column_if_missing(conn, "collections", column, ddl)

    rows = conn.execute(
        sa.text(
            """SELECT id, work, ordering, targets, library_root, report, state
               FROM collections
               ORDER BY created ASC, id ASC"""
        )
    ).mappings().all()
    claimed = set()
    for row in rows:
        try:
            report = json.loads(row["report"] or "{}")
            if not isinstance(report, dict):
                report = {}
        except Exception:
            report = {}
        lifecycle = "archived" if report.get("complete") else "collecting"
        owner_key = None
        if row["state"] != "deleted":
            try:
                work = json.loads(row["work"])
                targets = json.loads(row["targets"])
                if not isinstance(work, dict) or not isinstance(targets, list):
                    raise ValueError("invalid work or targets")
                candidate = compute_owner_key(
                    row["library_root"], work, row["ordering"], targets
                )
                if candidate not in claimed:
                    claimed.add(candidate)
                    owner_key = candidate
            except Exception:
                # Never allow a malformed legacy row to block migration startup.
                owner_key = None
        conn.execute(
            sa.text(
                "UPDATE collections SET lifecycle=:lifecycle, owner_key=:owner_key WHERE id=:id"
            ),
            {"lifecycle": lifecycle, "owner_key": owner_key, "id": row["id"]},
        )

    op.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS ux_collections_owner_key
           ON collections(owner_key)
           WHERE owner_key IS NOT NULL AND state <> 'deleted'"""
    )

    op.execute(
        """CREATE TABLE IF NOT EXISTS subscriptions (
            id TEXT PRIMARY KEY,
            collection_id TEXT NOT NULL UNIQUE REFERENCES collections(id),
            enabled INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active',
            feeds TEXT NOT NULL DEFAULT '[]',
            rules TEXT NOT NULL DEFAULT '{}',
            episode_offset INTEGER NOT NULL DEFAULT 0,
            start_episode INTEGER NOT NULL DEFAULT 1,
            expected_total INTEGER,
            air_weekday INTEGER,
            subtitle_assumption TEXT NOT NULL DEFAULT 'hardsub_zh_hans',
            allow_v2_replace INTEGER NOT NULL DEFAULT 0,
            skip_specials INTEGER NOT NULL DEFAULT 1,
            auto_complete_days INTEGER NOT NULL DEFAULT 21,
            last_polled_at REAL NOT NULL DEFAULT 0,
            next_poll_at REAL NOT NULL DEFAULT 0,
            last_item_at REAL NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL,
            updated TEXT NOT NULL
        )"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS feed_items (
            subscription_id TEXT NOT NULL REFERENCES subscriptions(id),
            guid TEXT NOT NULL,
            infohash TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            download_url TEXT NOT NULL,
            detail_url TEXT NOT NULL DEFAULT '',
            size_bytes INTEGER,
            published_at TEXT,
            parsed TEXT NOT NULL DEFAULT '{}',
            verdict TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            transfer_id TEXT,
            seen_at REAL NOT NULL,
            PRIMARY KEY(subscription_id, guid)
        )"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_feed_items_seen ON feed_items(subscription_id, seen_at)"
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS release_watches (
            collection_id TEXT PRIMARY KEY REFERENCES collections(id),
            enabled INTEGER NOT NULL DEFAULT 1,
            state TEXT NOT NULL DEFAULT 'idle',
            anchor_date TEXT,
            next_check_at REAL NOT NULL DEFAULT 0,
            last_checked_at REAL NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            candidates TEXT NOT NULL DEFAULT '[]',
            rejected_hashes TEXT NOT NULL DEFAULT '[]',
            chosen_transfer_id TEXT,
            policy_snapshot TEXT NOT NULL DEFAULT '{}',
            last_error TEXT NOT NULL DEFAULT '',
            updated TEXT NOT NULL
        )"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_release_watches_due ON release_watches(enabled, state, next_check_at)"
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_release_watches_due")
    op.drop_table("release_watches")
    op.execute("DROP INDEX IF EXISTS ix_feed_items_seen")
    op.drop_table("feed_items")
    op.drop_table("subscriptions")
    op.execute("DROP INDEX IF EXISTS ux_collections_owner_key")
    for column in ("owner_key", "upgrade", "target_mode", "lifecycle", "kind"):
        op.execute(f"ALTER TABLE collections DROP COLUMN {column}")
