"""区分同一秒内保存的多版订阅，阻止旧轮询覆盖新规则。"""

from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade():
    columns = op.get_bind().exec_driver_sql("PRAGMA table_info(subscriptions)")
    if "config_revision" not in {row[1] for row in columns}:
        op.execute("ALTER TABLE subscriptions ADD COLUMN config_revision INTEGER NOT NULL DEFAULT 0")


def downgrade():
    op.execute("ALTER TABLE subscriptions DROP COLUMN config_revision")
