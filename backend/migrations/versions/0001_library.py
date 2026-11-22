from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.execute("""CREATE TABLE settings (
        id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)""")
    op.execute("""CREATE TABLE collections (
        id TEXT PRIMARY KEY, identity TEXT NOT NULL UNIQUE, work TEXT NOT NULL,
        ordering TEXT NOT NULL, targets TEXT NOT NULL, policy TEXT NOT NULL,
        library_root TEXT NOT NULL, link_source TEXT, decisions TEXT NOT NULL DEFAULT '{}',
        created TEXT NOT NULL, updated TEXT NOT NULL, cancelled INTEGER DEFAULT 0,
        next_run REAL NOT NULL DEFAULT 0, lease TEXT, lease_until REAL DEFAULT 0,
        report TEXT NOT NULL DEFAULT '{}', failure TEXT)""")
    op.execute("""CREATE TABLE audit (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, collection_id TEXT REFERENCES collections(id),
        time TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL)""")
    op.execute("""CREATE TABLE plans (
        id TEXT PRIMARY KEY, collection_id TEXT NOT NULL REFERENCES collections(id),
        version TEXT NOT NULL, payload TEXT NOT NULL)""")
    op.execute("CREATE INDEX ix_collections_due ON collections(cancelled,next_run)")
    op.execute("CREATE INDEX ix_audit_collection ON audit(collection_id,seq)")


def downgrade():
    for table in ("plans", "audit", "collections", "settings"):
        op.drop_table(table)
