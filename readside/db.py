# -*- coding: utf-8 -*-
"""只读 SQLite 数据访问层。

与策略写入进程彻底分离，遵循 docs/product/v0.1/requirements.md §3.3：

* 以 URI ``file:...?mode=ro`` 打开，连接建立后立即执行 ``PRAGMA query_only=ON``；
* 读连接 ``busy_timeout=200ms``，只做短查询，调用方必须带 ``LIMIT``；
* 状态库不存在 / 被锁 / 不可读时抛出 :class:`DatabaseUnavailable`，
  上层服务会把它转换成“数据不可读”状态，不抛 500。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DB_FILENAME = "trader_state.db"
READ_BUSY_TIMEOUT_MS = 200
DEFAULT_LIMIT = 200
MAX_LIMIT = 5000

# 只读侧真正依赖的列；可选列缺失时由具体功能降级，不影响库整体可读。
REQUIRED_COLUMNS = {
    "equity": ("date", "nav"),
    "cash_flows": (
        "trade_date",
        "direction",
        "amount",
        "note",
        "source",
        "source_ref",
        "created_at",
        "deleted_at",
    ),
    "positions": ("symbol", "volume", "price", "cost"),
    "account": ("nav",),
    "meta": ("key", "value"),
}

OPTIONAL_COLUMNS = {
    "equity": ("available", "market_value", "updated_at"),
    "positions": (
        "pool",
        "available",
        "sellable",
        "volume_today",
        "prev_close",
        "today_cost",
        "fpnl",
        "fpnl_pct",
        "tp_price",
        "sl_price",
        "pnl_basis",
        "updated_at",
    ),
    "trades": ("ts", "pool", "symbol", "side", "volume", "price", "amount", "reason"),
}


class DatabaseUnavailable(RuntimeError):
    """状态库不存在、被锁或无法以只读方式打开。"""


def default_db_path() -> str:
    """默认状态库路径；可用环境变量 ``TRADER_STATE_DB`` 覆盖。"""
    env_path = os.environ.get("TRADER_STATE_DB")
    if env_path:
        return str(Path(env_path).expanduser())
    return str(ROOT_DIR / DEFAULT_DB_FILENAME)


def sqlite_uri(path: os.PathLike | str) -> str:
    """生成 SQLite 只读 URI。"""
    return Path(path).expanduser().resolve().as_uri() + "?mode=ro"


def connect_ro(path: Optional[os.PathLike | str] = None) -> sqlite3.Connection:
    """打开只读连接并立即锁定为 query_only。"""
    db_path = Path(path or default_db_path()).expanduser()
    if not db_path.is_file():
        raise DatabaseUnavailable("状态库不存在: %s" % db_path)

    try:
        conn = sqlite3.connect(
            sqlite_uri(db_path),
            uri=True,
            timeout=READ_BUSY_TIMEOUT_MS / 1000.0,
        )
    except sqlite3.Error as exc:  # pragma: no cover - 依赖运行环境
        raise DatabaseUnavailable("状态库无法以只读方式打开: %s" % exc) from exc

    conn.row_factory = sqlite3.Row
    # 连接建立后立即执行；写语句会在连接层直接失败。
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=%d" % READ_BUSY_TIMEOUT_MS)
    return conn


@contextmanager
def read_only(path: Optional[os.PathLike | str] = None):
    """只读连接上下文，退出时自动关闭。"""
    conn = connect_ro(path)
    try:
        yield conn
    finally:
        conn.close()


def normalize_limit(limit: int | None, default: int = DEFAULT_LIMIT, maximum: int = MAX_LIMIT) -> int:
    """把外部传入的 limit 收敛到合理范围，避免无界查询。"""
    try:
        value = int(limit)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        value = default
    if value <= 0:
        value = default
    return min(value, maximum)


def quote_ident(name: str) -> str:
    """SQLite 标识符转义。"""
    return '"' + str(name).replace('"', '""') + '"'


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (str(table),),
    ).fetchone()
    return row is not None


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not table_exists(conn, table):
        return set()
    rows = conn.execute("PRAGMA table_info(%s)" % quote_ident(table)).fetchall()
    return {str(row["name"]) for row in rows}


def first_trading_date(conn: sqlite3.Connection) -> Optional[str]:
    """资金曲线首个 equity 记录日；表或列缺失时返回 None。"""
    if not table_exists(conn, "equity"):
        return None
    if "date" not in table_columns(conn, "equity"):
        return None
    row = conn.execute(
        "SELECT date FROM equity WHERE date IS NOT NULL ORDER BY date ASC LIMIT 1"
    ).fetchone()
    return str(row["date"]) if row else None


def schema_status(conn: sqlite3.Connection) -> dict:
    """探测数据层是否已升级到本读侧所需的最小结构。"""
    missing_tables = []
    missing_columns: dict[str, list[str]] = {}
    optional_missing: dict[str, list[str]] = {}

    for table, required in REQUIRED_COLUMNS.items():
        if not table_exists(conn, table):
            missing_tables.append(table)
            missing_columns[table] = list(required)
            continue
        cols = table_columns(conn, table)
        absent = [col for col in required if col not in cols]
        if absent:
            missing_columns[table] = absent

    for table, optional in OPTIONAL_COLUMNS.items():
        if not table_exists(conn, table):
            optional_missing[table] = list(optional)
            continue
        cols = table_columns(conn, table)
        absent = [col for col in optional if col not in cols]
        if absent:
            optional_missing[table] = absent

    ok = not missing_tables and not missing_columns
    return {
        "status": "ok" if ok else "not_upgraded",
        "message": "ok" if ok else "数据层未升级",
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "optional_missing_columns": optional_missing,
    }


def select_columns(conn: sqlite3.Connection, table: str, wanted: Iterable[str]) -> str:
    """按实际列生成 SELECT 表达式；缺失列返回 NULL，避免旧库直接报错。"""
    cols = table_columns(conn, table)
    parts = []
    for name in wanted:
        if name in cols:
            parts.append(quote_ident(name))
        else:
            parts.append("NULL AS %s" % quote_ident(name))
    return ", ".join(parts)


def count_active_flows(conn: sqlite3.Connection, trade_date: str) -> Optional[int]:
    """某交易日未软删除的流水笔数；表不可用时返回 None。"""
    if not table_exists(conn, "cash_flows"):
        return None
    cols = table_columns(conn, "cash_flows")
    if not {"trade_date", "amount", "direction"}.issubset(cols):
        return None
    if "deleted_at" in cols:
        sql = (
            "SELECT COUNT(*) AS n FROM cash_flows "
            "WHERE trade_date=? AND (deleted_at IS NULL OR deleted_at='') LIMIT 1"
        )
    else:
        sql = "SELECT COUNT(*) AS n FROM cash_flows WHERE trade_date=? LIMIT 1"
    row = conn.execute(sql, (str(trade_date),)).fetchone()
    return int(row["n"]) if row else 0
