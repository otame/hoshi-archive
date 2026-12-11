import json

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"

_RETIRED_LIFECYCLES = frozenset({"watching_bd", "acquiring", "gated", "upgrading"})


def _parse_report_dict(raw):
    if raw is None or raw == "":
        return {}, False
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}, True
    if not isinstance(parsed, dict):
        return {}, True
    return parsed, False


def upgrade():
    op.execute("DROP INDEX IF EXISTS ix_release_watches_due")
    op.execute("DROP TABLE IF EXISTS release_watches")

    conn = op.get_bind()
    tables = {
        r[0]
        for r in conn.execute(
            sa.text("SELECT name FROM sqlite_master WHERE type='table'")
        ).fetchall()
    }
    subs_by_cid = {}
    if "subscriptions" in tables:
        for srow in conn.execute(
            sa.text("SELECT collection_id, enabled, status FROM subscriptions")
        ).mappings().all():
            subs_by_cid[srow["collection_id"]] = srow

    rows = conn.execute(
        sa.text(
            """SELECT id, kind, lifecycle, state, cancelled, report
               FROM collections"""
        )
    ).mappings().all()
    for row in rows:
        report, bad_report = _parse_report_dict(row["report"])
        lifecycle = row["lifecycle"] or "collecting"
        next_lifecycle = lifecycle
        if lifecycle in _RETIRED_LIFECYCLES:
            kind = row["kind"] or "archive"
            if kind == "tracking":
                sub = subs_by_cid.get(row["id"])
                active_sub = bool(
                    sub
                    and sub["enabled"]
                    and sub["status"] in ("active", "error")
                    and row["state"] == "active"
                    and not row["cancelled"]
                )
                next_lifecycle = "tracking" if active_sub else "aired"
            else:
                next_lifecycle = "archived" if report.get("complete") else "collecting"
        if bad_report or next_lifecycle != lifecycle:
            conn.execute(
                sa.text(
                    "UPDATE collections SET lifecycle=:lifecycle, report=:report WHERE id=:id"
                ),
                {
                    "lifecycle": next_lifecycle,
                    "report": "{}" if bad_report else row["report"],
                    "id": row["id"],
                },
            )

    existing_cols = {
        r[1] for r in conn.execute(sa.text("PRAGMA table_info(collections)")).fetchall()
    }
    if "upgrade" in existing_cols:
        op.execute("ALTER TABLE collections DROP COLUMN upgrade")


def downgrade():
    """Restore 0007 schema (collections.upgrade column, release_watches table and index).

    Data cleanup performed by upgrade() (dropped watch rows, normalized lifecycles,
    removed legacy upgrade JSON, and repaired malformed report payloads) is irreversible.
    """
    conn = op.get_bind()
    existing_cols = {
        r[1] for r in conn.execute(sa.text("PRAGMA table_info(collections)")).fetchall()
    }
    if "upgrade" not in existing_cols:
        conn.execute(
            sa.text(
                "ALTER TABLE collections ADD COLUMN upgrade TEXT NOT NULL DEFAULT '{}'"
            )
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
