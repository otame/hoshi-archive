"""按问题对象定位日志。用稀疏索引判断片单的当前报告中还有没有问题。"""

from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    columns = op.get_bind().exec_driver_sql("PRAGMA table_info(audit)")
    if "entity" not in {row[1] for row in columns}:
        op.execute("ALTER TABLE audit ADD COLUMN entity TEXT NOT NULL DEFAULT ''")
    op.execute("CREATE INDEX IF NOT EXISTS ix_audit_action ON audit(action,collection_id,entity,seq)")
    for field in ("issues", "scope_candidates"):
        op.execute(
            f"CREATE INDEX IF NOT EXISTS ix_collection_{field} ON collections(id) "
            f"WHERE CASE WHEN json_valid(report) THEN json_array_length(report,'$.{field}')>0 END"
        )


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_collection_scope_candidates")
    op.execute("DROP INDEX IF EXISTS ix_collection_issues")
    op.execute("DROP INDEX IF EXISTS ix_audit_action")
    op.execute("ALTER TABLE audit DROP COLUMN entity")
