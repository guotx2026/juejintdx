#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立 migration：创建 cash_flows 表与核对所需 meta 表。

不修改 ``state_store.py``；可重复执行。用法::

    python scripts/migrate_cash_flows.py [--db PATH]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from readside.db import default_db_path, table_columns, table_exists  # noqa: E402

CASH_FLOWS_DDL = """
CREATE TABLE IF NOT EXISTS cash_flows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date  TEXT NOT NULL,
    direction   TEXT NOT NULL CHECK (direction IN ('DEPOSIT', 'WITHDRAW')),
    amount      REAL NOT NULL CHECK (amount > 0),
    note        TEXT,
    source      TEXT,
    source_ref  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    deleted_at  TEXT
)
"""

META_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT
)
"""

INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_cash_flows_source_ref ON cash_flows(source_ref)",
    "CREATE INDEX IF NOT EXISTS idx_cash_flows_trade_date ON cash_flows(trade_date)",
)

# 允许在已有表上补齐的列；核心列缺失时无法安全迁移。
ADDABLE_COLUMNS = {
    "note": "TEXT",
    "source": "TEXT",
    "source_ref": "TEXT",
    "created_at": "TEXT",
    "deleted_at": "TEXT",
}
CORE_COLUMNS = ("trade_date", "direction", "amount")


class MigrationError(RuntimeError):
    pass


def migrate(db_path: str | Path) -> dict:
    path = Path(db_path).expanduser()
    if not path.parent.exists():
        raise MigrationError("数据库目录不存在: %s" % path.parent)

    created_db = not path.exists()
    conn = sqlite3.connect(str(path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    added_columns = []
    try:
        table_existed = table_exists(conn, "cash_flows")
        with conn:
            conn.execute(CASH_FLOWS_DDL)
            conn.execute(META_DDL)
            cols = table_columns(conn, "cash_flows")
            for name, ddl_type in ADDABLE_COLUMNS.items():
                if name not in cols:
                    conn.execute(
                        "ALTER TABLE cash_flows ADD COLUMN %s %s" % (name, ddl_type)
                    )
                    added_columns.append(name)
            cols = table_columns(conn, "cash_flows")
            missing_core = [name for name in CORE_COLUMNS if name not in cols]
            if missing_core:
                raise MigrationError(
                    "cash_flows 缺少核心列 %s，无法自动迁移" % ", ".join(missing_core)
                )
            for ddl in INDEX_DDL:
                conn.execute(ddl)

        null_refs = conn.execute(
            "SELECT COUNT(*) AS n FROM cash_flows WHERE source_ref IS NULL OR source_ref=''"
        ).fetchone()["n"]
        columns = table_columns(conn, "cash_flows")
    finally:
        conn.close()

    return {
        "status": "ok",
        "db": str(path),
        "created_db": created_db,
        "cash_flows_existed": bool(table_existed),
        "added_columns": added_columns,
        "null_source_ref_rows": int(null_refs),
        "columns": sorted(columns),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="创建 cash_flows 表与索引（独立 migration）")
    parser.add_argument("--db", default=default_db_path(), help="状态库路径")
    args = parser.parse_args(argv)
    try:
        result = migrate(args.db)
    except (MigrationError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
