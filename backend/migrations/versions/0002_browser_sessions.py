from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""CREATE TABLE browser_sessions (
        token_key TEXT PRIMARY KEY, expires REAL NOT NULL)""")


def downgrade():
    op.drop_table("browser_sessions")
