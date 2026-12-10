"""辅助库的结构迁移已并入 backend/db.py；保留这里的名字，旧的 import 仍然可用。"""

from .db import add_column_if_missing, ensure_schema, migrate_schema, table_columns

__all__ = ["add_column_if_missing", "ensure_schema", "migrate_schema", "table_columns"]
