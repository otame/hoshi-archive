from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute("""CREATE TABLE known_devices (
        token_key TEXT PRIMARY KEY, expires REAL NOT NULL)""")


def downgrade():
    op.drop_table("known_devices")
