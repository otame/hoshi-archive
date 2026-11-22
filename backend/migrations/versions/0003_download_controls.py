from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute(
        "ALTER TABLE collections ADD COLUMN state TEXT NOT NULL DEFAULT 'active'"
    )
    op.execute(
        "ALTER TABLE collections ADD COLUMN control_note TEXT NOT NULL DEFAULT ''"
    )


def downgrade():
    op.execute("ALTER TABLE collections DROP COLUMN control_note")
    op.execute("ALTER TABLE collections DROP COLUMN state")
