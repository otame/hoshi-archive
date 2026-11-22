from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.execute("CREATE TABLE retained_downloads (collection TEXT PRIMARY KEY)")
    op.execute("""INSERT INTO retained_downloads SELECT id FROM collections
        WHERE json_extract(report, '$.complete')=1 OR
        (json_array_length(targets)>0 AND json_extract(report,'$.progress.published')>=json_array_length(targets))""")


def downgrade():
    op.drop_table("retained_downloads")
