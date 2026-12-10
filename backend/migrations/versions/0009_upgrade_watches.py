from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade():
    # 自动洗版：每张片单一行，记录上次检查、已试过的发行包和这张片单是否单独关掉。
    op.execute(
        """CREATE TABLE IF NOT EXISTS upgrade_watches (
            collection_id TEXT PRIMARY KEY REFERENCES collections(id),
            disabled INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'idle',
            message TEXT NOT NULL DEFAULT '',
            next_check_at REAL NOT NULL DEFAULT 0,
            last_checked_at REAL NOT NULL DEFAULT 0,
            tried TEXT NOT NULL DEFAULT '[]',
            transfer_id TEXT,
            target_collection TEXT,
            release_title TEXT NOT NULL DEFAULT '',
            updated TEXT NOT NULL
        )"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_upgrade_watches_due ON upgrade_watches(disabled, next_check_at)"
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_upgrade_watches_due")
    op.execute("DROP TABLE IF EXISTS upgrade_watches")
