"""Separate control retries and downloaded inputs from the media worker's timer."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"

_COLUMNS = {
    "control_due": "REAL",
    "control_version": "INTEGER",
    "media_revision": "INTEGER",
    "download_seq": "INTEGER",
}


def upgrade():
    existing = {r[1] for r in op.get_bind().execute(sa.text("PRAGMA table_info(collections)"))}
    for name, kind in _COLUMNS.items():
        if name not in existing:
            op.execute(f"ALTER TABLE collections ADD COLUMN {name} {kind} NOT NULL DEFAULT 0")
    for name, kind in (("inspect_at", "REAL"), ("inspect_snapshot", "TEXT")):
        if name not in existing:
            op.execute(f"ALTER TABLE collections ADD COLUMN {name} {kind}")
    op.execute("CREATE INDEX IF NOT EXISTS inspection_due ON collections(inspect_at) WHERE inspect_at IS NOT NULL")
    op.execute("""CREATE TABLE IF NOT EXISTS online_subtitles(
        collection_id TEXT NOT NULL, episode TEXT NOT NULL, source_identity TEXT NOT NULL,
        version_id TEXT NOT NULL, media_revision INTEGER NOT NULL, next_run REAL NOT NULL DEFAULT 0,
        issues TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(collection_id,episode))""")
    op.execute("CREATE INDEX IF NOT EXISTS online_subtitles_due ON online_subtitles(next_run)")
    op.execute("""UPDATE collections SET control_due=MAX(0, next_run)
                  WHERE state IN ('pausing','resuming','deleting') AND control_due=0""")
    # Manual edits and control commands can arrive while a file is being copied.
    # Scheduling, lease renewal and progress alone must not invalidate a plan.
    op.execute("""CREATE TRIGGER IF NOT EXISTS collection_input_changed
        AFTER UPDATE OF state, cancelled, work, ordering, targets, library_root, policy,
                        decisions, link_source, kind, target_mode ON collections
        WHEN OLD.state IS NOT NEW.state OR OLD.cancelled IS NOT NEW.cancelled
          OR OLD.work IS NOT NEW.work OR OLD.ordering IS NOT NEW.ordering
          OR OLD.targets IS NOT NEW.targets OR OLD.library_root IS NOT NEW.library_root
          OR OLD.policy IS NOT NEW.policy OR OLD.decisions IS NOT NEW.decisions
          OR OLD.link_source IS NOT NEW.link_source OR OLD.kind IS NOT NEW.kind
          OR OLD.target_mode IS NOT NEW.target_mode
        BEGIN
          UPDATE collections SET media_revision=media_revision+1 WHERE id=NEW.id;
        END""")


def downgrade():
    op.execute("DROP TABLE IF EXISTS online_subtitles")
    op.execute("DROP INDEX IF EXISTS inspection_due")
    op.execute("DROP TRIGGER IF EXISTS collection_input_changed")
    op.execute("""UPDATE collections SET next_run=control_due
                  WHERE state IN ('pausing','resuming','deleting')""")
    for name in (*_COLUMNS, "inspect_at", "inspect_snapshot"):
        op.execute(f"ALTER TABLE collections DROP COLUMN {name}")
