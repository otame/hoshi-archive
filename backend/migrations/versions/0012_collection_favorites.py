"""Store each collection's local favorite independently of media scheduling."""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    existing = {r[1] for r in op.get_bind().execute(sa.text("PRAGMA table_info(collections)"))}
    if "favorited_at" not in existing:
        op.execute("ALTER TABLE collections ADD COLUMN favorited_at TEXT")


def downgrade():
    op.execute("ALTER TABLE collections DROP COLUMN favorited_at")
