import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    # 自动洗版：洗版下载上一次「有进展」时在下载器里的位置（已下字节、下载器计的活动时长），
    # 用来判断下载是不是卡住了，卡住就换下一个发行包。
    conn = op.get_bind()
    existing = {
        row[1]
        for row in conn.execute(sa.text("PRAGMA table_info(upgrade_watches)")).fetchall()
    }
    if "progress_mark" not in existing:
        op.execute(
            "ALTER TABLE upgrade_watches ADD COLUMN progress_mark TEXT NOT NULL DEFAULT '{}'"
        )


def downgrade():
    op.execute("ALTER TABLE upgrade_watches DROP COLUMN progress_mark")
