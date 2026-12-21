"""Move local favorites from library collections to catalog subjects."""

from alembic import op

from backend.catalog.inventory import parse_subject_link

revision = "0013"
down_revision = "0012"


def _has_old_column(conn):
    return any(row[1] == "favorited_at" for row in conn.exec_driver_sql("PRAGMA table_info(collections)"))


def upgrade():
    conn = op.get_bind()
    op.execute("""CREATE TABLE IF NOT EXISTS subject_favorites (
        subject_id INTEGER PRIMARY KEY, favorited_at TEXT NOT NULL)""")
    # 没有关联条目的片单无法自动迁移，同一条目也可能有多张片单。保留原始记录供降级。
    op.execute("""CREATE TABLE IF NOT EXISTS legacy_favorites_0012 (
        collection_id TEXT PRIMARY KEY, favorited_at TEXT NOT NULL)""")
    if not _has_old_column(conn):
        return
    op.execute("""INSERT OR IGNORE INTO legacy_favorites_0012(collection_id, favorited_at)
                  SELECT id, favorited_at FROM collections
                  WHERE state <> 'deleted' AND favorited_at IS NOT NULL""")
    rows = conn.exec_driver_sql("""SELECT link_source, favorited_at FROM collections
                                   WHERE state <> 'deleted' AND favorited_at IS NOT NULL""")
    for link, stamp in rows:
        try:
            subject_id = parse_subject_link(link)
        except (ValueError, RecursionError):
            continue
        if subject_id is not None and 1 <= subject_id <= 999_999_999_999:
            conn.exec_driver_sql(
                """INSERT INTO subject_favorites(subject_id, favorited_at) VALUES(?, ?)
                   ON CONFLICT(subject_id) DO UPDATE SET favorited_at=max(favorited_at, excluded.favorited_at)""",
                (subject_id, stamp),
            )
    op.execute("ALTER TABLE collections DROP COLUMN favorited_at")


def downgrade():
    """Restore the pre-upgrade marks. New subject marks have no unique collection."""
    if not _has_old_column(op.get_bind()):
        op.execute("ALTER TABLE collections ADD COLUMN favorited_at TEXT")
    op.execute("""UPDATE collections SET favorited_at=old.favorited_at
                  FROM legacy_favorites_0012 AS old
                  WHERE collections.id=old.collection_id AND collections.state <> 'deleted'""")
    op.drop_table("legacy_favorites_0012")
    op.drop_table("subject_favorites")
