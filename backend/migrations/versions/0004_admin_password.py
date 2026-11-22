from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("""CREATE TABLE admin_password (
        id INTEGER PRIMARY KEY CHECK(id=1),
        salt BLOB NOT NULL,
        iterations INTEGER NOT NULL,
        verifier BLOB NOT NULL
    )""")


def downgrade():
    op.drop_table("admin_password")
