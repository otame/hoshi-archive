"""补充订阅条目与看板热路径索引。"""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_feed_items_verdict_seen "
        "ON feed_items(verdict, seen_at DESC)"
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_feed_items_verdict_seen")
