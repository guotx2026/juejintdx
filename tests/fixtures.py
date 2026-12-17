# -*- coding: utf-8 -*-
"""只读侧测试用的最小状态库夹具。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

CASH_FLOWS_DDL = """
CREATE TABLE IF NOT EXISTS cash_flows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date  TEXT NOT NULL,
    direction   TEXT NOT NULL,
    amount      REAL NOT NULL,
    note        TEXT,
    source      TEXT,
    source_ref  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    deleted_at  TEXT
)
"""

EQUITY_ROWS = [
    ("2026-06-18", 1050000.0, 300000.0, 750000.0, "2026-06-18 15:05:00"),
    ("2026-06-19", 1020000.0, 290000.0, 730000.0, "2026-06-19 15:05:00"),
    ("2026-06-22", 1221000.0, 120000.0, 1101000.0, "2026-06-22 15:05:00"),
]

FLOW_ROWS = [
    ("2026-06-16", "DEPOSIT", 999.0, "开户前入金", "manual", "auto:pre-base"),
    ("2026-06-18", "DEPOSIT", 50000.0, "初始入金", "manual", "auto:dep-0618"),
    ("2026-06-19", "WITHDRAW", 30000.0, "部分出金", "manual", "auto:wd-0619"),
]

POSITION_ROWS = [
    {
        "symbol": "600000",
        "pool": "池A",
        "volume": 800,
        "available": 500,
        "sellable": 500,
        "volume_today": 300,
        "cost": 10.2,
        "price": 11.0,
        "fpnl": 640.0,
        "fpnl_pct": 0.0784,
        "tp_price": 12.0,
        "sl_price": 9.5,
        "prev_close": 10.0,
        "today_cost": 10.5,
        "pnl_basis": "mixed",
        "updated_at": "2026-06-22 15:00:00",
    },
    {
        "symbol": "000001",
        "pool": "池A",
        "volume": 200,
        "available": 200,
        "sellable": 200,
        "volume_today": 0,
        "cost": 8.0,
        "price": 9.0,
        "fpnl": 200.0,
        "fpnl_pct": 0.125,
        "tp_price": 9.6,
        "sl_price": 7.6,
        "prev_close": None,
        "today_cost": None,
        "pnl_basis": "missing",
        "updated_at": "2026-06-22 15:00:00",
    },
    {
        "symbol": "000002",
        "pool": "池B",
        "volume": 100,
        "available": 0,
        "sellable": 0,
        "volume_today": 100,
        "cost": 10.5,
        "price": 11.0,
        "fpnl": 50.0,
        "fpnl_pct": 0.0476,
        "tp_price": 12.0,
        "sl_price": 9.5,
        "prev_close": None,
        "today_cost": None,
        "pnl_basis": "cost",
        "updated_at": "2026-06-22 15:00:00",
    },
]


def make_db(
    path,
    *,
    with_cash_flows: bool = True,
    with_prev_close: bool = True,
    seed_positions: bool = True,
    check_through: str | None = "2026-06-19",
    seed_flows: bool = True,
) -> str:
    """创建只读侧测试库；默认包含标准权益、持仓、流水与核对标记。"""
    db_path = str(Path(path))
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE equity (
            date TEXT PRIMARY KEY, nav REAL, available REAL,
            market_value REAL, updated_at TEXT
        );
        CREATE TABLE account (
            id INTEGER PRIMARY KEY, nav REAL, available REAL,
            market_value REAL, updated_at TEXT
        );
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, pool TEXT,
            symbol TEXT, side TEXT, volume INTEGER, price REAL,
            amount REAL, reason TEXT
        );
        CREATE TABLE meta (
            key TEXT PRIMARY KEY, value TEXT, updated_at TEXT
        );
        """
    )
    if with_prev_close:
        conn.executescript(
            """
            CREATE TABLE positions (
                symbol TEXT PRIMARY KEY, pool TEXT, volume INTEGER,
                available INTEGER, sellable INTEGER, volume_today INTEGER,
                cost REAL, price REAL, fpnl REAL, fpnl_pct REAL,
                tp_price REAL, sl_price REAL, prev_close REAL,
                today_cost REAL, pnl_basis TEXT, updated_at TEXT
            );
            """
        )
    else:
        conn.executescript(
            """
            CREATE TABLE positions (
                symbol TEXT PRIMARY KEY, pool TEXT, volume INTEGER,
                available INTEGER, sellable INTEGER, volume_today INTEGER,
                cost REAL, price REAL, fpnl REAL, fpnl_pct REAL,
                tp_price REAL, sl_price REAL, updated_at TEXT
            );
            """
        )

    conn.executemany(
        "INSERT INTO equity(date, nav, available, market_value, updated_at) "
        "VALUES(?,?,?,?,?)",
        EQUITY_ROWS,
    )
    conn.execute(
        "INSERT INTO account(id, nav, available, market_value, updated_at) "
        "VALUES(1,?,?,?,?)",
        (1221000.0, 120000.0, 1101000.0, "2026-06-22 15:00:00"),
    )

    if seed_positions:
        for row in POSITION_ROWS:
            payload = dict(row)
            if not with_prev_close:
                payload.pop("prev_close", None)
                payload.pop("today_cost", None)
                payload.pop("pnl_basis", None)
            columns = list(payload.keys())
            conn.execute(
                "INSERT INTO positions(%s) VALUES(%s)"
                % (", ".join(columns), ", ".join("?" for _ in columns)),
                tuple(payload[column] for column in columns),
            )

    conn.executemany(
        "INSERT INTO trades(ts, pool, symbol, side, volume, price, amount, reason) "
        "VALUES(?,?,?,?,?,?,?,?)",
        [
            ("2026-06-22 10:00:00", "池A", "600000", "BUY", 100, 10.4, 1040.0, ""),
            ("2026-06-22 11:00:00", "池A", "600000", "BUY", 200, 10.6, 2120.0, ""),
        ],
    )

    if with_cash_flows:
        conn.execute(CASH_FLOWS_DDL)
        conn.execute(
            "CREATE UNIQUE INDEX ux_cash_flows_source_ref ON cash_flows(source_ref)"
        )
        if seed_flows:
            conn.executemany(
                "INSERT INTO cash_flows(trade_date, direction, amount, note, source, "
                "source_ref, created_at, deleted_at) VALUES(?,?,?,?,?,?,?,NULL)",
                [
                    (
                        trade_date,
                        direction,
                        amount,
                        note,
                        source,
                        source_ref,
                        "2026-06-22 15:06:00",
                    )
                    for trade_date, direction, amount, note, source, source_ref in FLOW_ROWS
                ],
            )

    checks = {
        "2026-06-18": {"rows": 1, "cum_net_flow": 50000.0},
        "2026-06-19": {"rows": 1, "cum_net_flow": 20000.0},
        "2026-06-22": {"rows": 0, "cum_net_flow": 20000.0},
    }
    if check_through and with_cash_flows and seed_flows:
        for trade_date, marker in checks.items():
            if trade_date > check_through:
                continue
            payload = dict(marker)
            payload["checked_at"] = "2026-06-22 15:06:12"
            conn.execute(
                "INSERT INTO meta(key, value, updated_at) VALUES(?,?,?)",
                (
                    "cash_flow_check:" + trade_date,
                    json.dumps(payload, ensure_ascii=False),
                    "2026-06-22 15:06:12",
                ),
            )

    conn.commit()
    conn.close()
    return db_path
