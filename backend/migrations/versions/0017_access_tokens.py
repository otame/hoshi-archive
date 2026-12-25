"""给脚本和 AI agent 用的访问令牌，只存哈希。"""

from alembic import op

revision = "0017"
down_revision = "0016"


def upgrade():
    op.execute("""CREATE TABLE IF NOT EXISTS access_tokens (
        id TEXT PRIMARY KEY, name TEXT NOT NULL,
        scope TEXT NOT NULL CHECK (scope IN ('read','operate','full')),
        token_key TEXT NOT NULL UNIQUE, hint TEXT NOT NULL,
        created REAL NOT NULL, expires REAL, last_used REAL)""")


def downgrade():
    op.drop_table("access_tokens")
