# -*- coding: utf-8 -*-
"""Web 只读接口的数据组装（REST + SSE 共用）。

一切数据都通过 :mod:`readside.db` 的只读连接读取，不写任何表；口径计算复用
:mod:`readside.service` / :mod:`readside.calibers`，缺表、缺列、缺核对键时
返回降级结构而不是抛 500。

``degraded`` 原因码（空字符串表示无降级）：

====================  ==================================================
``db_unavailable``    状态库不存在 / 被锁 / 不可读
``schema_not_upgraded`` 缺表或缺必需列
``account_not_reported`` 账户概览为空
``no_equity_records`` 尚未记录收盘权益
``no_prev_trading_day`` 没有上一交易日权益，今日盈亏不可算
``cash_flow_check_pending`` 当日净入金未核对或核对不一致
``missing_prev_close`` 部分持仓缺复权昨收，今日盈亏显示“—”
``pnl_estimated``     混合仓今仓成本为估算值
``no_base_date``      资金曲线基准日未建立
``heartbeat_missing`` 没有策略心跳记录
====================  ==================================================

百分比字段（``today_pnl_pct`` / ``range_return`` / ``max_drawdown``）统一返回
**小数比率**（0.0123 = 1.23%），由前端负责乘以 100 与格式化。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable, Optional

import auto_picks
import security_names

from . import calibers, event_rules
from .db import (
    MAX_LIMIT,
    DatabaseUnavailable,
    normalize_limit,
    read_only,
    schema_status,
    select_columns,
    table_columns,
    table_exists,
)
from .service import (
    CHECK_KEY_PREFIX,
    SHANGHAI_TZ,
    build_account_today_pnl,
    build_equity_view,
    build_positions_view,
    load_account_row,
    load_positions_rows,
    read_meta_json,
    today_shanghai,
)

DEGRADED_DB = "db_unavailable"
DEGRADED_SCHEMA = "schema_not_upgraded"
DEGRADED_ACCOUNT = "account_not_reported"
DEGRADED_NO_EQUITY = "no_equity_records"
DEGRADED_NO_PREV_DAY = "no_prev_trading_day"
DEGRADED_CHECK_PENDING = "cash_flow_check_pending"
DEGRADED_PREV_CLOSE = "missing_prev_close"
DEGRADED_ESTIMATED = "pnl_estimated"
DEGRADED_NO_BASE = "no_base_date"
DEGRADED_HEARTBEAT = "heartbeat_missing"

# 自动选股只读视图：与 auto_picks.py / scripts/pick_stats.py 共用同一套表与口径。
PICK_COLUMNS = ("pick_date", "code", "batch", "level", "level_rank", "entry_price")
PICK_RETURN_COLUMNS = (
    "pick_id",
    "horizon",
    "return_pct",
    "max_gain_pct",
    "max_drawdown_pct",
    "peak_drawdown_pct",
)
FUNNEL_COLUMNS = ("snapshot_date", "candidate", "pullback", "shrink", "focus")
BOARD_COLUMNS = ("snapshot_date", "board_code")
PARAM_COLUMNS = ("snapshot_date", "key", "value")
DEFAULT_FUNNEL_DAYS = 30
# 交易块里的成交明细：只做展示，不并入 events 列表，避免重复计数。
TRADES_LIMIT = 50

HEARTBEAT_RUNNING_SECONDS = 60
HEARTBEAT_DELAYED_SECONDS = 180
HEARTBEAT_STATE_TEXT = {
    "running": "运行中",
    "delayed": "延迟",
    "offline": "已失联",
    "not_started": "未启动",
}

POSITION_FIELDS = (
    "symbol",
    "pool",
    "volume",
    "available",
    "sellable",
    "volume_today",
    "cost",
    "price",
    "fpnl",
    "fpnl_pct",
    "tp_price",
    "sl_price",
    "prev_close",
    "today_cost",
    "pnl_basis",
    "today_pnl",
    "today_pnl_pct",
    "updated_at",
)

STOP_NEAR_RATIO = Decimal("0.025")


def now_text() -> str:
    """当前 Asia/Shanghai 时间文本。"""
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def parse_timestamp(value) -> Optional[datetime]:
    """解析状态库里常见的几种时间文本；无法解析时返回 None。"""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    for fmt, size in (
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%dT%H:%M:%S", 19),
        ("%Y-%m-%d %H:%M", 16),
        ("%Y-%m-%d", 10),
    ):
        try:
            return datetime.strptime(text[:size], fmt)
        except ValueError:
            continue
    return None


def _latest_text(*values) -> Optional[str]:
    texts = [str(value) for value in values if isinstance(value, str) and value.strip()]
    return max(texts) if texts else None


def _sum_money(values) -> float:
    total = Decimal("0")
    for value in values:
        dec = calibers.to_decimal(value)
        if dec is not None:
            total += dec
    return calibers.money(total) or 0.0


def _volume(row: dict) -> int:
    try:
        return max(0, int(float(row.get("volume") or 0)))
    except (TypeError, ValueError):
        return 0


def _row_market_value(row: dict) -> Optional[Decimal]:
    price = calibers.to_decimal(row.get("price"))
    volume = _volume(row)
    if price is None or volume <= 0:
        return None
    return price * volume


def _row_cost_value(row: dict) -> Optional[Decimal]:
    cost = calibers.to_decimal(row.get("cost"))
    volume = _volume(row)
    if cost is None or volume <= 0:
        return None
    return cost * volume


def _row_fpnl(row: dict) -> Optional[Decimal]:
    """浮动盈亏优先取柜台 fpnl，缺失时按（现价 − 成本）× 持仓量。"""
    fpnl = calibers.to_decimal(row.get("fpnl"))
    if fpnl is not None:
        return fpnl
    price = calibers.to_decimal(row.get("price"))
    cost = calibers.to_decimal(row.get("cost"))
    volume = _volume(row)
    if price is None or cost is None or volume <= 0:
        return None
    return (price - cost) * volume


def _int_or_none(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _meta_int(value) -> int:
    number = _int_or_none(value)
    return number if number is not None and number > 0 else 0


# ---------------------------------------------------------------------------
# 指纹：后台循环每 2–3 秒读一次，用来判断是否需要广播
# ---------------------------------------------------------------------------


def _table_signature(conn: sqlite3.Connection, table: str, parts: list[str]) -> dict:
    if not table_exists(conn, table):
        return {"table": table, "state": "missing"}
    cols = table_columns(conn, table)
    expressions = []
    for name, expr in parts:
        if name is None or name in cols:
            expressions.append(expr)
    if not expressions:
        return {"table": table, "state": "not_upgraded"}
    try:
        row = conn.execute("SELECT %s FROM %s" % (", ".join(expressions), table)).fetchone()
    except sqlite3.Error:
        return {"table": table, "state": "unreadable"}
    return {"table": table, "state": dict(row) if row is not None else None}


def read_version(conn: sqlite3.Connection) -> str:
    """只读抽样算出快照版本号；版本不变就不广播，多个客户端共享同一次读。"""
    today = today_shanghai()
    state: dict = {"today": today}

    if not table_exists(conn, "account"):
        state["account"] = "missing"
    else:
        cols = table_columns(conn, "account")
        if "nav" not in cols:
            state["account"] = "not_upgraded"
        else:
            select = select_columns(
                conn, "account", ("nav", "available", "market_value", "nav_source", "updated_at")
            )
            where = " WHERE id=1" if "id" in cols else ""
            row = conn.execute("SELECT %s FROM account%s LIMIT 1" % (select, where)).fetchone()
            state["account"] = dict(row) if row is not None else None

    state["positions"] = _table_signature(
        conn,
        "positions",
        [
            (None, "COUNT(*) AS n"),
            ("volume", "COALESCE(SUM(volume), 0) AS volume"),
            ("cost", "COALESCE(SUM(cost), 0) AS cost"),
            ("price", "COALESCE(SUM(price), 0) AS price"),
            ("updated_at", "COALESCE(MAX(updated_at), '') AS updated_at"),
        ],
    )
    state["equity"] = _table_signature(
        conn,
        "equity",
        [
            (None, "COUNT(*) AS n"),
            ("date", "COALESCE(MAX(date), '') AS date"),
            ("nav", "COALESCE(SUM(nav), 0) AS nav"),
            ("updated_at", "COALESCE(MAX(updated_at), '') AS updated_at"),
        ],
    )
    state["cash_flows"] = _table_signature(
        conn,
        "cash_flows",
        [
            (None, "COUNT(*) AS n"),
            ("amount", "COALESCE(SUM(amount), 0) AS amount"),
            ("created_at", "COALESCE(MAX(created_at), '') AS created_at"),
            ("deleted_at", "COALESCE(SUM(CASE WHEN deleted_at IS NULL OR deleted_at='' THEN 1 ELSE 0 END), 0) AS active"),
        ],
    )
    state["trades"] = _table_signature(
        conn,
        "trades",
        [
            (None, "COUNT(*) AS n"),
            ("id", "COALESCE(MAX(id), 0) AS id"),
            ("ts", "COALESCE(MAX(ts), '') AS ts"),
        ],
    )

    if table_exists(conn, "meta") and {"key", "value"}.issubset(table_columns(conn, "meta")):
        row = conn.execute(
            "SELECT value FROM meta WHERE key=? LIMIT 1",
            (CHECK_KEY_PREFIX + today,),
        ).fetchone()
        state["check_today"] = row["value"] if row is not None else None
    else:
        state["check_today"] = "not_upgraded"

    raw = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# /api/overview
# ---------------------------------------------------------------------------


def _overview_degraded(account: dict, positions_view: dict, today_view: dict) -> str:
    if account.get("status") == "unavailable" or positions_view.get("status") == "unavailable":
        return DEGRADED_DB
    if account.get("status") == "not_upgraded" or positions_view.get("status") == "not_upgraded":
        return DEGRADED_SCHEMA
    if account.get("status") == "not_reported":
        return DEGRADED_ACCOUNT

    today_status = today_view.get("status")
    if today_status == "unavailable":
        return DEGRADED_DB
    if today_status == "not_upgraded":
        return DEGRADED_SCHEMA
    if today_view.get("verification") != "verified":
        message = str(today_view.get("message") or "")
        if today_status == "no_prev_day":
            return DEGRADED_NO_PREV_DAY
        if "基准日" in message:
            return DEGRADED_NO_BASE
        if "尚未记录收盘权益" in message:
            return DEGRADED_NO_EQUITY
        return DEGRADED_CHECK_PENDING

    # 概览的指标不依赖 prev_close；缺昨收只在 /api/positions 里降级。
    return ""


def build_overview(conn: sqlite3.Connection, trade_date: Optional[str] = None) -> dict:
    """首屏账户概览：总权益、今日盈亏、可用、持仓市值、浮动盈亏、持仓只数。"""
    trade_date = trade_date or today_shanghai()
    account = load_account_row(conn)
    positions_view = build_positions_view(conn, trade_date=trade_date, limit=500)
    today_view = build_account_today_pnl(conn, trade_date=trade_date)

    account_row = account.get("row") or {}
    rows = positions_view.get("rows") or []

    nav = calibers.money(account_row.get("nav"))
    available = calibers.money(account_row.get("available"))
    market_value = calibers.money(account_row.get("market_value"))
    nav_source = account_row.get("nav_source")

    positions_market_value = _sum_money(_row_market_value(row) for row in rows)
    if market_value is None and rows:
        market_value = positions_market_value
    if nav is None and available is not None and market_value is not None:
        nav_dec = calibers.to_decimal(available)
        mv_dec = calibers.to_decimal(market_value)
        if nav_dec is not None and mv_dec is not None:
            nav = calibers.money(nav_dec + mv_dec)
            nav_source = nav_source or "fallback"

    verified = today_view.get("verification") == "verified"
    position_count = sum(1 for row in rows if _volume(row) > 0)
    data_ts = _latest_text(account_row.get("updated_at"), *(row.get("updated_at") for row in rows))

    return {
        "nav": nav,
        "today_pnl": today_view.get("value") if verified else None,
        "today_pnl_pct": today_view.get("pct") if verified else None,
        "today_pnl_verified": verified,
        "today_pnl_status": today_view.get("status"),
        "available": available,
        "market_value": market_value,
        "fpnl": _sum_money(_row_fpnl(row) for row in rows),
        "position_count": position_count,
        "nav_source": nav_source,
        "trade_date": trade_date,
        "data_ts": data_ts,
        "degraded": _overview_degraded(account, positions_view, today_view),
    }


def unavailable_overview() -> dict:
    return {
        "nav": None,
        "today_pnl": None,
        "today_pnl_pct": None,
        "today_pnl_verified": False,
        "today_pnl_status": "unavailable",
        "available": None,
        "market_value": None,
        "fpnl": None,
        "position_count": 0,
        "nav_source": None,
        "trade_date": today_shanghai(),
        "data_ts": None,
        "degraded": DEGRADED_DB,
    }


# ---------------------------------------------------------------------------
# /api/positions
# ---------------------------------------------------------------------------


def _security_names(conn: sqlite3.Connection) -> dict:
    """策略盘前写入的证券名称缓存；键缺失/老库时返回空表，不影响持仓读取。"""
    result = read_meta_json(conn, security_names.META_KEY)
    if result.get("status") != "ok":
        return {}
    return security_names.names_from_meta(result.get("value"))


def _prev_close_sources(conn: sqlite3.Connection) -> dict:
    if not table_exists(conn, "positions"):
        return {}
    cols = table_columns(conn, "positions")
    if "symbol" not in cols or "prev_close_source" not in cols:
        return {}
    rows = conn.execute(
        "SELECT symbol, prev_close_source FROM positions LIMIT ?",
        (500,),
    ).fetchall()
    return {str(row["symbol"]): row["prev_close_source"] for row in rows}


def _risk_status(row: dict) -> str:
    """风控状态：接近/触发止损、正常、未启用、价格缺失。"""
    price = calibers.to_decimal(row.get("price"))
    stop = calibers.to_decimal(row.get("sl_price"))
    take = calibers.to_decimal(row.get("tp_price"))
    stop_on = stop is not None and stop > 0
    take_on = take is not None and take > 0
    if not stop_on and not take_on:
        return "disabled"
    if price is None or price <= 0:
        return "unknown"
    if stop_on and price <= stop:
        return "stop_breached"
    if stop_on and price <= stop * (Decimal("1") + STOP_NEAR_RATIO):
        return "near_stop"
    return "normal"


def _positions_degraded(view: dict, summary: dict) -> str:
    status = view.get("status")
    if status == "unavailable":
        return DEGRADED_DB
    if status == "not_upgraded":
        return DEGRADED_SCHEMA
    if summary.get("missing_prev_close_count"):
        return DEGRADED_PREV_CLOSE
    for row in view.get("rows") or []:
        if row.get("pnl_basis") == "estimated":
            return DEGRADED_ESTIMATED
    return ""


def build_positions_payload(conn: sqlite3.Connection, trade_date: Optional[str] = None) -> dict:
    """持仓明细 + 合计 + 缺昨收只数；字段名供前端直接消费。"""
    trade_date = trade_date or today_shanghai()
    view = build_positions_view(conn, trade_date=trade_date, limit=500)
    sources = _prev_close_sources(conn)
    name_map = _security_names(conn)
    summary = view.get("summary") or calibers.summarize_position_pnl([])

    rows = []
    for row in view.get("rows") or []:
        item = {field: row.get(field) for field in POSITION_FIELDS}
        symbol = str(row.get("symbol") or "").strip().upper()
        name = name_map.get(symbol)
        item["name"] = name or None
        item["name_display"] = security_names.display_name(symbol, name)
        item["prev_close_source"] = sources.get(str(row.get("symbol") or ""))
        item["risk_status"] = _risk_status(row)
        rows.append(item)

    data_ts = _latest_text(*(row.get("updated_at") for row in rows))
    today_pnl_total = summary.get("value")
    if view.get("status") not in ("ok", "partial"):
        # 缺列 / 表未升级时逐行今日盈亏都不可算，合计不返回 0 误导前端。
        today_pnl_total = None
    return {
        "trade_date": trade_date,
        "positions": rows,
        "names": name_map,
        "total": {
            "count": sum(1 for row in rows if _volume(row) > 0),
            "today_pnl": today_pnl_total,
            "fpnl": _sum_money(_row_fpnl(row) for row in rows),
            "market_value": _sum_money(_row_market_value(row) for row in rows),
            "cost": _sum_money(_row_cost_value(row) for row in rows),
            "missing_prev_close_count": summary.get("missing_prev_close_count", 0),
        },
        "missing_prev_close_count": summary.get("missing_prev_close_count", 0),
        "missing_prev_close_symbols": summary.get("missing_prev_close_symbols", []),
        "data_ts": data_ts,
        "degraded": _positions_degraded(view, summary),
    }


def unavailable_positions() -> dict:
    return {
        "trade_date": today_shanghai(),
        "positions": [],
        "names": {},
        "total": {
            "count": 0,
            "today_pnl": None,
            "fpnl": None,
            "market_value": None,
            "cost": None,
            "missing_prev_close_count": 0,
        },
        "missing_prev_close_count": 0,
        "missing_prev_close_symbols": [],
        "data_ts": None,
        "degraded": DEGRADED_DB,
    }


# ---------------------------------------------------------------------------
# /api/equity
# ---------------------------------------------------------------------------


def normalize_days(days) -> int:
    if isinstance(days, str) and days.strip().lower() == "all":
        return MAX_LIMIT
    value = _int_or_none(days)
    if value is None or value <= 0:
        value = 90
    return min(value, MAX_LIMIT)


def build_equity_payload(conn: sqlite3.Connection, days="90") -> dict:
    """资金曲线：净入金口径现算，区间收益 / 最大回撤 / 交易日数同步给出。"""
    limit = normalize_days(days)
    view = build_equity_view(conn, limit=limit)
    rows = view.get("rows") or []

    points = [
        {
            "date": row.get("date"),
            "adjusted_nav": row.get("adjusted_nav"),
            "net_flow": row.get("net_flow"),
            "cum_net_flow": row.get("cum_net_flow"),
            "nav": row.get("nav"),
        }
        for row in rows
    ]

    drawdown = view.get("max_drawdown")
    drawdown_value = drawdown.get("value") if isinstance(drawdown, dict) else None
    metrics = {
        "range_return": view.get("range_return"),
        "max_drawdown": drawdown_value,
        "trading_days": len(points),
    }
    if isinstance(drawdown, dict):
        metrics["max_drawdown_peak_date"] = drawdown.get("peak_date")
        metrics["max_drawdown_trough_date"] = drawdown.get("trough_date")

    check_status = view.get("check_status") or "not_reported"
    status = view.get("status")
    if status == "unavailable":
        degraded = DEGRADED_DB
    elif status == "not_upgraded":
        degraded = DEGRADED_SCHEMA
    elif not points:
        degraded = DEGRADED_NO_EQUITY
    elif check_status != "ok":
        degraded = DEGRADED_CHECK_PENDING
    elif not view.get("base_date"):
        degraded = DEGRADED_NO_BASE
    else:
        degraded = ""

    data_ts = _latest_text(rows[-1].get("updated_at")) if rows else None
    return {
        "days": days if isinstance(days, str) else str(days),
        "points": points,
        "metrics": metrics,
        "base_date": view.get("base_date"),
        "check_status": check_status,
        "data_ts": data_ts,
        "degraded": degraded,
    }


def unavailable_equity(days="90") -> dict:
    return {
        "days": str(days),
        "points": [],
        "metrics": {"range_return": None, "max_drawdown": None, "trading_days": 0},
        "base_date": None,
        "check_status": "unavailable",
        "data_ts": None,
        "degraded": DEGRADED_DB,
    }


# ---------------------------------------------------------------------------
# /api/status
# ---------------------------------------------------------------------------


def _heartbeat_state(age: Optional[float]) -> str:
    if age is None:
        return "not_started"
    if age <= HEARTBEAT_RUNNING_SECONDS:
        return "running"
    if age <= HEARTBEAT_DELAYED_SECONDS:
        return "delayed"
    return "offline"


def _load_pool_items(
    conn: sqlite3.Connection,
    positions_rows: list,
    pool_sizes: dict,
) -> dict:
    if not table_exists(conn, "pools"):
        return {"status": "not_upgraded", "items": []}
    cols = table_columns(conn, "pools")
    if "pool_name" not in cols:
        return {"status": "not_upgraded", "items": []}

    wanted = (
        "pool_name",
        "max_symbols",
        "buy_amount",
        "take_profit",
        "stop_loss",
        "trail_trigger",
        "trail_drawdown",
        "blk_file",
        "updated_at",
    )
    select = select_columns(conn, "pools", wanted)
    rows = conn.execute(
        "SELECT %s FROM pools ORDER BY pool_name ASC LIMIT ?" % select,
        (200,),
    ).fetchall()

    held: dict[str, int] = {}
    for row in positions_rows:
        if _volume(row) <= 0:
            continue
        pool = str(row.get("pool") or "池外")
        held[pool] = held.get(pool, 0) + 1

    items = []
    for row in rows:
        item = dict(row)
        name = str(item.get("pool_name") or "")
        held_count = held.get(name, 0)
        max_symbols = _int_or_none(item.get("max_symbols")) or 0
        item["held_count"] = held_count
        item["symbol_count"] = _meta_int((pool_sizes or {}).get(name))
        item["full"] = bool(max_symbols and held_count >= max_symbols)
        items.append(item)
    return {"status": "ok", "items": items}


def _event_summary(conn: sqlite3.Connection, window: int = 500) -> dict:
    empty = {
        "status": "not_upgraded",
        "window": 0,
        "total": 0,
        "info": 0,
        "warn": 0,
        "error": 0,
        "other": 0,
        "latest": None,
        "latest_id": None,
    }
    if not table_exists(conn, "events"):
        return empty
    cols = table_columns(conn, "events")
    if not {"id", "level"}.issubset(cols):
        return empty

    select = select_columns(conn, "events", ("id", "ts", "level", "pool", "symbol", "message"))
    rows = conn.execute(
        "SELECT %s FROM events ORDER BY id DESC LIMIT ?" % select,
        (normalize_limit(window, default=500, maximum=MAX_LIMIT),),
    ).fetchall()
    counts = {"info": 0, "warn": 0, "error": 0, "other": 0}
    for row in rows:
        level = str(row["level"] or "").strip().upper()
        if level == "INFO":
            counts["info"] += 1
        elif level == "WARN":
            counts["warn"] += 1
        elif level == "ERROR":
            counts["error"] += 1
        else:
            counts["other"] += 1
    latest = dict(rows[0]) if rows else None
    return {
        "status": "ok",
        "window": len(rows),
        "total": len(rows),
        "info": counts["info"],
        "warn": counts["warn"],
        "error": counts["error"],
        "other": counts["other"],
        "latest": latest,
        "latest_id": latest.get("id") if latest else None,
    }


def build_status_payload(conn: sqlite3.Connection, trade_date: Optional[str] = None) -> dict:
    """策略四态、心跳年龄、策略元数据、池与订阅、事件摘要。"""
    trade_date = trade_date or today_shanghai()
    heartbeat = read_meta_json(conn, "heartbeat")
    heartbeat_value = heartbeat.get("value")
    heartbeat_at = heartbeat_value if isinstance(heartbeat_value, str) else None

    parsed = parse_timestamp(heartbeat_at)
    now = datetime.now(SHANGHAI_TZ).replace(tzinfo=None)
    if parsed is None:
        heartbeat_age = None
    else:
        heartbeat_age = max(0.0, (now - parsed).total_seconds())
    state = _heartbeat_state(heartbeat_age)

    strategy_result = read_meta_json(conn, "strategy_status")
    strategy = strategy_result.get("value") if strategy_result.get("status") == "ok" else None
    if not isinstance(strategy, dict):
        strategy = None

    last_bar_result = read_meta_json(conn, "last_bar_at")
    last_bar = last_bar_result.get("value") if isinstance(last_bar_result.get("value"), str) else None
    last_snapshot_result = read_meta_json(conn, "last_snapshot")
    last_snapshot = (
        last_snapshot_result.get("value")
        if isinstance(last_snapshot_result.get("value"), str)
        else None
    )
    snapshot_ok_result = read_meta_json(conn, "snapshot_ok_at")
    snapshot_ok_at = (
        snapshot_ok_result.get("value")
        if isinstance(snapshot_ok_result.get("value"), str)
        else None
    )

    pool_sizes_result = read_meta_json(conn, "pool_sizes")
    pool_sizes = pool_sizes_result.get("value") if pool_sizes_result.get("status") == "ok" else {}
    if not isinstance(pool_sizes, dict):
        pool_sizes = {}

    positions = load_positions_rows(conn, limit=500)
    positions_rows = positions.get("rows") or []
    pools = _load_pool_items(conn, positions_rows, pool_sizes)

    subscriptions = {
        # 订阅余量只在策略进程内存里，状态库没有落盘，如实标记“未上报”。
        "status": "not_reported",
        "subscribed": None,
        "limit": None,
        "universe_symbols": sum(_meta_int(value) for value in pool_sizes.values()),
    }

    data_ts = _latest_text(heartbeat_at, last_snapshot, snapshot_ok_at)
    if heartbeat.get("status") == "not_upgraded":
        degraded = DEGRADED_SCHEMA
    elif heartbeat_at is None:
        degraded = DEGRADED_HEARTBEAT
    else:
        degraded = ""

    return {
        "state": state,
        "state_text": HEARTBEAT_STATE_TEXT.get(state, state),
        "heartbeat_at": heartbeat_at,
        "heartbeat_age": heartbeat_age,
        "last_bar_at": last_bar,
        "thresholds": {
            "running_max_seconds": HEARTBEAT_RUNNING_SECONDS,
            "delayed_max_seconds": HEARTBEAT_DELAYED_SECONDS,
        },
        "strategy": strategy,
        "last_snapshot": last_snapshot,
        "snapshot_ok_at": snapshot_ok_at,
        "pools": pools["items"],
        "pools_status": pools["status"],
        "subscriptions": subscriptions,
        "events_summary": _event_summary(conn),
        "trade_date": trade_date,
        "server_ts": now_text(),
        "data_ts": data_ts,
        "degraded": degraded,
    }


def unavailable_status() -> dict:
    return {
        "state": "not_started",
        "state_text": HEARTBEAT_STATE_TEXT["not_started"],
        "heartbeat_at": None,
        "heartbeat_age": None,
        "last_bar_at": None,
        "thresholds": {
            "running_max_seconds": HEARTBEAT_RUNNING_SECONDS,
            "delayed_max_seconds": HEARTBEAT_DELAYED_SECONDS,
        },
        "strategy": None,
        "last_snapshot": None,
        "snapshot_ok_at": None,
        "pools": [],
        "pools_status": "not_upgraded",
        "subscriptions": {
            "status": "not_reported",
            "subscribed": None,
            "limit": None,
            "universe_symbols": 0,
        },
        "events_summary": {
            "status": "not_upgraded",
            "window": 0,
            "total": 0,
            "info": 0,
            "warn": 0,
            "error": 0,
            "other": 0,
            "latest": None,
            "latest_id": None,
        },
        "trade_date": today_shanghai(),
        "server_ts": now_text(),
        "data_ts": None,
        "degraded": DEGRADED_DB,
    }


# ---------------------------------------------------------------------------
# /api/events
# ---------------------------------------------------------------------------


def _empty_events_payload(degraded: str, trades_status: str) -> dict:
    return {
        "events": [],
        "latest_id": None,
        "data_ts": None,
        "degraded": degraded,
        "rules": event_rules.describe_rules(),
        "trades": [],
        "trades_status": trades_status,
        "trades_limit": TRADES_LIMIT,
    }


def _load_recent_trades(conn: sqlite3.Connection, limit: int = TRADES_LIMIT) -> dict:
    """最近成交明细（trades 表）；缺表或缺关键列时降级为空。"""
    if not table_exists(conn, "trades"):
        return {"status": DEGRADED_SCHEMA, "rows": []}
    cols = table_columns(conn, "trades")
    if not {"ts", "symbol", "side", "volume", "price"}.issubset(cols):
        return {"status": DEGRADED_SCHEMA, "rows": []}
    select = select_columns(
        conn,
        "trades",
        ("id", "ts", "pool", "symbol", "side", "volume", "price", "amount", "reason"),
    )
    order = "id DESC" if "id" in cols else "ts DESC"
    rows = conn.execute(
        "SELECT %s FROM trades ORDER BY %s LIMIT ?" % (select, order),
        (normalize_limit(limit, default=TRADES_LIMIT, maximum=MAX_LIMIT),),
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        side = item.get("side")
        item["side"] = str(side).strip().upper() if side is not None else None
        items.append(item)
    return {"status": "ok", "rows": items}


def build_events_payload(
    conn: sqlite3.Connection,
    since_id: Optional[int] = None,
    limit: int = 200,
) -> dict:
    """按 id 倒序返回事件；``since_id`` 用于增量拉取，``latest_id`` 作游标。

    每条事件带 ``category``（trade / system）与归类依据 ``rule``，规则本身由
    :mod:`readside.event_rules` 统一维护；``trades`` 只作交易块的成交明细展示，
    不并入 ``events``。
    """
    limit = normalize_limit(limit, default=200, maximum=MAX_LIMIT)
    if not table_exists(conn, "events"):
        return _empty_events_payload(DEGRADED_SCHEMA, DEGRADED_SCHEMA)
    cols = table_columns(conn, "events")
    if "id" not in cols:
        return _empty_events_payload(DEGRADED_SCHEMA, DEGRADED_SCHEMA)

    latest_select = select_columns(conn, "events", ("id", "ts"))
    latest_row = conn.execute(
        "SELECT %s FROM events ORDER BY id DESC LIMIT 1" % latest_select
    ).fetchone()
    latest_id = latest_row["id"] if latest_row is not None else None
    latest_ts = latest_row["ts"] if latest_row is not None else None

    select = select_columns(conn, "events", ("id", "ts", "level", "pool", "symbol", "message"))
    clauses = []
    params: list = []
    sid = _int_or_none(since_id)
    if sid is not None and sid > 0:
        clauses.append("id > ?")
        params.append(sid)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    rows = conn.execute(
        "SELECT %s FROM events%s ORDER BY id DESC LIMIT ?" % (select, where),
        tuple(params),
    ).fetchall()

    events = []
    for row in rows:
        item = dict(row)
        level = item.get("level")
        item["level"] = str(level).strip().upper() if level is not None else None
        item.update(event_rules.classify(item.get("message")))
        events.append(item)
    trades = _load_recent_trades(conn)
    return {
        "events": events,
        "latest_id": latest_id,
        "data_ts": _latest_text(latest_ts),
        "degraded": "",
        "rules": event_rules.describe_rules(),
        "trades": trades["rows"],
        "trades_status": trades["status"],
        "trades_limit": TRADES_LIMIT,
    }


def unavailable_events() -> dict:
    return _empty_events_payload(DEGRADED_DB, DEGRADED_DB)


# ---------------------------------------------------------------------------
# /api/picks、/api/funnel、/api/pick-stats（自动选股只读视图）
# ---------------------------------------------------------------------------


def _to_float(value) -> Optional[float]:
    number = calibers.to_decimal(value)
    return float(number) if number is not None else None


def _date_key(value) -> Optional[str]:
    """YYYY-MM-DD / YYYYMMDD -> YYYYMMDD；无法识别时返回 None。"""
    text = re.sub(r"[^0-9]", "", str(value or ""))
    return text if len(text) == 8 else None


def _iso_date(value) -> Optional[str]:
    key = _date_key(value)
    if key is None:
        return None
    return "%s-%s-%s" % (key[:4], key[4:6], key[6:8])


def _iso_month(value) -> Optional[str]:
    text = re.sub(r"[^0-9]", "", str(value or ""))
    if len(text) != 6:
        return None
    return "%s-%s" % (text[:4], text[4:6])


def _code6(value) -> Optional[str]:
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    return digits[-6:] if len(digits) >= 6 else (digits or None)


def _days_since(value) -> Optional[int]:
    key = _date_key(value)
    if key is None:
        return None
    try:
        picked = datetime.strptime(key, "%Y%m%d").date()
    except ValueError:
        return None
    today = datetime.now(SHANGHAI_TZ).date()
    return max(0, (today - picked).days)


def _missing_columns(conn: sqlite3.Connection, table: str, required) -> list[str]:
    if not table_exists(conn, table):
        return list(required)
    cols = table_columns(conn, table)
    return [name for name in required if name not in cols]


def _latest_value(conn: sqlite3.Connection, table: str, column: str, where: str = "", params=()):
    sql = "SELECT MAX(%s) AS value FROM %s" % (column, table)
    if where:
        sql += " WHERE " + where
    try:
        row = conn.execute(sql, tuple(params)).fetchone()
    except sqlite3.Error:
        return None
    return row["value"] if row is not None else None


def _latest_prices(conn: sqlite3.Connection) -> dict:
    """持仓快照里的现价，仅用于已持仓的入选股；不额外请求行情。"""
    if not table_exists(conn, "positions"):
        return {}
    cols = table_columns(conn, "positions")
    if not {"symbol", "price"}.issubset(cols):
        return {}
    rows = conn.execute(
        "SELECT symbol, price FROM positions LIMIT ?",
        (MAX_LIMIT,),
    ).fetchall()
    prices = {}
    for row in rows:
        code = _code6(row["symbol"])
        price = _to_float(row["price"])
        if code and price is not None and price > 0:
            prices[code] = price
    return prices


def _pick_level_label(level) -> str:
    return auto_picks.LEVEL_LABEL.get(str(level or ""), str(level or "—"))


def _empty_picks_payload(
    date_text: Optional[str],
    batch: str,
    level: Optional[str],
    status: str,
    message: str,
    degraded: str = "",
) -> dict:
    return {
        "date": date_text,
        "batch": batch,
        "level": level,
        "status": status,
        "message": message,
        "count": 0,
        "levels": {name: 0 for name in auto_picks.LEVELS},
        "picks": [],
        "latest_date": None,
        "data_ts": None,
        "degraded": degraded,
    }


def build_picks_payload(
    conn: sqlite3.Connection,
    date: Optional[str] = None,
    batch: str = "funnel",
    level: Optional[str] = None,
) -> dict:
    """当日入选股票；层级按累计口径过滤（focus 也包含更深层）。"""
    batch = str(batch or "").strip().lower()
    if batch not in auto_picks.BATCHES:
        batch = auto_picks.CHAIN_FUNNEL
    level = str(level or "").strip().lower() or None
    if level not in auto_picks.LEVELS:
        level = None

    missing = _missing_columns(conn, "stock_picks", PICK_COLUMNS)
    if missing:
        return _empty_picks_payload(
            _iso_date(date),
            batch,
            level,
            "not_upgraded",
            "数据层未升级：stock_picks 缺少 %s" % "、".join(missing),
            DEGRADED_SCHEMA,
        )

    latest = _latest_value(conn, "stock_picks", "pick_date", "batch=?", (batch,))
    target = _date_key(date) or latest
    if not target:
        return _empty_picks_payload(
            None,
            batch,
            level,
            "empty",
            "还没有该批次的选股记录",
        )

    select = select_columns(
        conn,
        "stock_picks",
        (
            "pick_date",
            "code",
            "symbol",
            "name",
            "entry_price",
            "batch",
            "level",
            "level_rank",
            "source",
            "updated_at",
            "imported_at",
        ),
    )
    clauses = ["batch=?", "pick_date=?"]
    params: list = [batch, target]
    rank = auto_picks.LEVEL_RANK.get(level) if level else None
    if rank is not None:
        clauses.append("COALESCE(level_rank, 99) >= ?")
        params.append(rank)
    rows = conn.execute(
        "SELECT %s FROM stock_picks WHERE %s "
        "ORDER BY COALESCE(level_rank, 99) ASC, code ASC LIMIT ?"
        % (select, " AND ".join(clauses)),
        tuple(params + [MAX_LIMIT]),
    ).fetchall()

    names = _security_names(conn)
    prices = _latest_prices(conn)
    picks = []
    level_counts = {name: 0 for name in auto_picks.LEVELS}
    for row in rows:
        code = str(row["code"] or "").strip()
        symbol = str(row["symbol"] or "").strip() or None
        item_level = str(row["level"] or "").strip() or None
        if item_level in level_counts:
            level_counts[item_level] += 1
        raw_name = (
            names.get(str(symbol or "").upper())
            or names.get(code)
            or security_names.clean_name(row["name"])
        )
        entry_price = _to_float(row["entry_price"])
        price = prices.get(_code6(code) or "")
        change_pct = None
        if price is not None and entry_price is not None and entry_price > 0:
            change_pct = round(price / entry_price - 1, 6)
        row_level_rank = row["level_rank"]
        try:
            row_level_rank = int(row_level_rank)
        except (TypeError, ValueError):
            row_level_rank = auto_picks.LEVEL_RANK.get(item_level)
        picks.append(
            {
                "symbol": symbol,
                "code": code,
                "name": raw_name,
                "name_display": security_names.display_name(code or symbol, raw_name),
                "level": item_level,
                "level_rank": row_level_rank,
                "level_label": _pick_level_label(item_level),
                "entry_price": entry_price,
                "price": price,
                "change_pct": change_pct,
                "batch": row["batch"],
                "pick_date": _iso_date(row["pick_date"]),
                "days_since": _days_since(row["pick_date"]),
                "source": row["source"],
                "time": _latest_text(row["updated_at"], row["imported_at"]),
            }
        )

    data_ts = _latest_text(*(item["time"] for item in picks))
    payload = _empty_picks_payload(
        _iso_date(target),
        batch,
        level,
        "ok" if picks else "empty",
        "" if picks else "当日暂无入选记录",
    )
    payload.update(
        {
            "count": len(picks),
            "levels": level_counts,
            "picks": picks,
            "latest_date": _iso_date(latest),
            "data_ts": data_ts,
        }
    )
    return payload


def unavailable_picks(date=None, batch="funnel", level=None) -> dict:
    return _empty_picks_payload(
        _iso_date(date),
        str(batch or "funnel"),
        level,
        "unavailable",
        "选股数据不可读",
        DEGRADED_DB,
    )


def _ratio_pct(numerator, denominator) -> Optional[float]:
    if not denominator:
        return None
    return round(float(numerator) / float(denominator) * 100, 1)


def _conversion(candidate, pullback, shrink, focus) -> dict:
    return {
        "candidate_to_pullback_pct": _ratio_pct(pullback, candidate),
        "pullback_to_shrink_pct": _ratio_pct(shrink, pullback),
        "shrink_to_focus_pct": _ratio_pct(focus, shrink),
        "candidate_to_focus_pct": _ratio_pct(focus, candidate),
    }


def _empty_funnel_payload(days: int, status: str, message: str, degraded: str = "") -> dict:
    return {
        "days": days,
        "status": status,
        "message": message,
        "window_start": None,
        "window_end": None,
        "latest_date": None,
        "active_days": 0,
        "counts": {name: 0 for name in auto_picks.LEVELS},
        "conversion": _conversion(0, 0, 0, 0),
        "conversion_status": "insufficient_data",
        "latest": None,
        "daily": [],
        "boards": [],
        "boards_status": "not_upgraded",
        "boards_date": None,
        "params": {},
        "params_status": "not_upgraded",
        "params_date": None,
        "data_ts": None,
        "degraded": degraded,
    }


def _read_boards(conn: sqlite3.Connection, window_end: Optional[str]) -> tuple[list, str, Optional[str]]:
    missing = _missing_columns(conn, "board_snapshots", BOARD_COLUMNS)
    if missing:
        return [], "not_upgraded", None
    date_value = _latest_value(
        conn,
        "board_snapshots",
        "snapshot_date",
        "snapshot_date<=?",
        (window_end,),
    )
    if not date_value:
        return [], "ok", None
    select = select_columns(
        conn,
        "board_snapshots",
        ("snapshot_date", "board_code", "board_name", "source"),
    )
    rows = conn.execute(
        "SELECT %s FROM board_snapshots WHERE snapshot_date=? ORDER BY board_code ASC LIMIT ?"
        % select,
        (date_value, MAX_LIMIT),
    ).fetchall()
    boards = []
    for row in rows:
        code = str(row["board_code"] or "").strip()
        name = str(row["board_name"] or "").strip() or None
        boards.append(
            {
                "code": code,
                "name": name,
                "name_display": name or (code + "（未同步）"),
                "date": _iso_date(row["snapshot_date"]),
                "source": row["source"],
            }
        )
    return boards, "ok", _iso_date(date_value)


def _read_params(conn: sqlite3.Connection, window_end: Optional[str]) -> tuple[dict, str, Optional[str]]:
    missing = _missing_columns(conn, "pick_params", PARAM_COLUMNS)
    if missing:
        return {}, "not_upgraded", None
    date_value = _latest_value(
        conn,
        "pick_params",
        "snapshot_date",
        "snapshot_date<=?",
        (window_end,),
    )
    if not date_value:
        return {}, "ok", None
    select = select_columns(conn, "pick_params", ("snapshot_date", "key", "value", "source"))
    rows = conn.execute(
        "SELECT %s FROM pick_params WHERE snapshot_date=? ORDER BY key ASC LIMIT ?" % select,
        (date_value, MAX_LIMIT),
    ).fetchall()
    params = {}
    for row in rows:
        key = str(row["key"] or "").strip()
        if key:
            params[key] = _to_float(row["value"])
    return params, "ok", _iso_date(date_value)


def build_funnel_payload(conn: sqlite3.Connection, days="30") -> dict:
    """最近 N 天五级漏斗数量、转化率、RMBK 热门板块与最新参数。"""
    days = normalize_limit(days, default=DEFAULT_FUNNEL_DAYS, maximum=3650)
    missing = _missing_columns(conn, "funnel_snapshots", FUNNEL_COLUMNS)
    if missing:
        return _empty_funnel_payload(
            days,
            "not_upgraded",
            "数据层未升级：funnel_snapshots 缺少 %s" % "、".join(missing),
            DEGRADED_SCHEMA,
        )

    latest = _latest_value(conn, "funnel_snapshots", "snapshot_date")
    if not latest:
        return _empty_funnel_payload(
            days,
            "insufficient_data",
            "还没有漏斗快照：等待选股程序导入",
        )

    try:
        latest_date = datetime.strptime(_date_key(latest), "%Y%m%d").date()
    except (TypeError, ValueError):
        return _empty_funnel_payload(days, "insufficient_data", "漏斗快照日期不合法")
    start_key = (latest_date - timedelta(days=days - 1)).strftime("%Y%m%d")

    select = select_columns(
        conn,
        "funnel_snapshots",
        ("snapshot_date", "candidate", "pullback", "shrink", "focus", "imported_at"),
    )
    rows = conn.execute(
        "SELECT %s FROM funnel_snapshots WHERE snapshot_date>=? AND snapshot_date<=? "
        "ORDER BY snapshot_date ASC LIMIT ?" % select,
        (start_key, latest, MAX_LIMIT),
    ).fetchall()
    if not rows:
        return _empty_funnel_payload(
            days,
            "insufficient_data",
            "筛选范围内没有漏斗快照",
        )

    daily = []
    totals = {name: 0 for name in auto_picks.LEVELS}
    imported = []
    for row in rows:
        counts = {
            name: max(0, int(row[name] or 0))
            for name in auto_picks.LEVELS
        }
        for name in auto_picks.LEVELS:
            totals[name] += counts[name]
        if row["imported_at"]:
            imported.append(row["imported_at"])
        daily.append(
            {
                "date": _iso_date(row["snapshot_date"]),
                "candidate": counts["candidate"],
                "pullback": counts["pullback"],
                "shrink": counts["shrink"],
                "focus": counts["focus"],
                "conversion": _conversion(
                    counts["candidate"], counts["pullback"], counts["shrink"], counts["focus"]
                ),
            }
        )

    active_days = sum(1 for item in daily if item["candidate"] > 0)
    boards, boards_status, boards_date = _read_boards(conn, latest)
    params, params_status, params_date = _read_params(conn, latest)
    return {
        "days": days,
        "status": "ok",
        "message": "",
        "window_start": _iso_date(start_key),
        "window_end": _iso_date(latest),
        "latest_date": _iso_date(latest),
        "active_days": active_days,
        "counts": totals,
        "conversion": _conversion(
            totals["candidate"], totals["pullback"], totals["shrink"], totals["focus"]
        ),
        "conversion_status": "ok" if totals["candidate"] > 0 else "insufficient_data",
        "latest": daily[-1],
        "daily": daily,
        "boards": boards,
        "boards_status": boards_status,
        "boards_date": boards_date,
        "params": params,
        "params_status": params_status,
        "params_date": params_date,
        "data_ts": _latest_text(*imported),
        "degraded": "",
    }


def unavailable_funnel(days="30") -> dict:
    return _empty_funnel_payload(
        normalize_limit(days, default=DEFAULT_FUNNEL_DAYS, maximum=3650),
        "unavailable",
        "选股数据不可读",
        DEGRADED_DB,
    )


def _empty_pick_stats_payload(
    batch: str,
    group_by: str,
    status: str,
    reason: str,
    degraded: str = "",
) -> dict:
    return {
        "batch": batch,
        "group_by": group_by,
        "from": None,
        "to": None,
        "status": status,
        "reason": reason,
        "min_samples": auto_picks.DEFAULT_MIN_SAMPLES,
        "target_pct": auto_picks.DEFAULT_TARGET_PCT,
        "horizons": {},
        "groups": [],
        "catalog": {
            "total_picks": 0,
            "by_batch": {},
            "by_level": {},
            "by_source": {},
            "first_date": None,
            "last_date": None,
            "with_entry_price": 0,
        },
        "data_ts": None,
        "degraded": degraded,
    }


def build_pick_stats_payload(
    conn: sqlite3.Connection,
    batch: Optional[str] = "funnel",
    group_by: Optional[str] = "level",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> dict:
    """前向收益统计；口径与 scripts/pick_stats.py 完全一致。"""
    batch = str(batch or "").strip().lower() or None
    if batch not in auto_picks.BATCHES:
        batch = auto_picks.CHAIN_FUNNEL
    group_by = "month" if str(group_by or "").strip().lower() == "month" else "level"

    missing = _missing_columns(conn, "stock_picks", PICK_COLUMNS)
    if missing:
        return _empty_pick_stats_payload(
            batch,
            group_by,
            "not_upgraded",
            "数据层未升级：stock_picks 缺少 %s" % "、".join(missing),
            DEGRADED_SCHEMA,
        )
    missing = _missing_columns(conn, "stock_pick_returns", PICK_RETURN_COLUMNS)
    if missing:
        return _empty_pick_stats_payload(
            batch,
            group_by,
            "not_upgraded",
            "数据层未升级：stock_pick_returns 缺少 %s" % "、".join(missing),
            DEGRADED_SCHEMA,
        )

    from_key = _date_key(date_from)
    to_key = _date_key(date_to)
    select = select_columns(
        conn,
        "stock_picks",
        (
            "id",
            "pick_date",
            "code",
            "batch",
            "level",
            "level_rank",
            "entry_price",
            "source",
            "updated_at",
        ),
    )
    clauses = ["batch=?"]
    params: list = [batch]
    if from_key:
        clauses.append("pick_date>=?")
        params.append(from_key)
    if to_key:
        clauses.append("pick_date<=?")
        params.append(to_key)
    picks = [
        dict(row)
        for row in conn.execute(
            "SELECT %s FROM stock_picks WHERE %s ORDER BY pick_date, code LIMIT ?"
            % (select, " AND ".join(clauses)),
            tuple(params + [MAX_LIMIT]),
        )
    ]

    if not picks:
        payload = _empty_pick_stats_payload(batch, group_by, "insufficient_data", "没有选股记录")
        payload["from"] = _iso_date(from_key)
        payload["to"] = _iso_date(to_key)
        return payload

    ids = [pick["id"] for pick in picks]
    returns = []
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        returns.extend(
            dict(row)
            for row in conn.execute(
                "SELECT * FROM stock_pick_returns WHERE pick_id IN (%s)" % marks,
                chunk,
            )
        )
    by_id = {pick["id"]: pick for pick in picks}
    merged = []
    for row in returns:
        pick = by_id.get(row.get("pick_id"))
        if not pick:
            continue
        item = dict(pick)
        item.update(row)
        merged.append(item)

    horizons = list(auto_picks.DEFAULT_HORIZONS)
    overall = {
        str(horizon): auto_picks._summarize(
            merged, horizon, auto_picks.DEFAULT_TARGET_PCT, auto_picks.DEFAULT_MIN_SAMPLES
        )
        for horizon in horizons
    }

    group_ids: dict = {}
    group_rows: dict = {}
    for pick in picks:
        key = auto_picks._group_key(pick, group_by)
        group_ids.setdefault(key, set()).add(pick["id"])
    for row in merged:
        key = auto_picks._group_key(row, group_by)
        group_rows.setdefault(key, []).append(row)

    if group_by == "level":
        keys = sorted(group_ids, key=lambda name: auto_picks.LEVEL_RANK.get(name, 99))
    else:
        keys = sorted(group_ids)
    groups = []
    for key in keys:
        rows = group_rows.get(key, [])
        summary = {
            str(horizon): auto_picks._summarize(
                rows, horizon, auto_picks.DEFAULT_TARGET_PCT, auto_picks.DEFAULT_MIN_SAMPLES
            )
            for horizon in horizons
        }
        groups.append(
            {
                "key": _iso_month(key) if group_by == "month" else key,
                "label": _pick_level_label(key) if group_by == "level" else _iso_month(key),
                "n_picks": len(group_ids[key]),
                "horizons": summary,
            }
        )

    returns_ok = any(item.get("status") == "ok" for item in overall.values())
    computed_at = _latest_text(*(row.get("computed_at") for row in returns))
    updated_at = _latest_text(*(pick.get("updated_at") for pick in picks))
    payload = {
        "batch": batch,
        "group_by": group_by,
        "from": _iso_date(from_key),
        "to": _iso_date(to_key),
        "status": "ok" if returns_ok else "insufficient_data",
        "reason": "" if returns_ok else (
            "还没有可用的前向收益：先运行 pick_stats.py refresh"
            if not merged
            else "样本不足，继续积累"
        ),
        "min_samples": auto_picks.DEFAULT_MIN_SAMPLES,
        "target_pct": auto_picks.DEFAULT_TARGET_PCT,
        "horizons": overall,
        "groups": groups,
        "catalog": {
            "total_picks": len(picks),
            "by_batch": auto_picks._counts(picks, "batch"),
            "by_level": auto_picks._counts(picks, "level"),
            "by_source": auto_picks._counts(picks, "source"),
            "first_date": _iso_date(min((pick["pick_date"] for pick in picks), default=None)),
            "last_date": _iso_date(max((pick["pick_date"] for pick in picks), default=None)),
            "with_entry_price": sum(1 for pick in picks if pick["entry_price"]),
        },
        "data_ts": _latest_text(computed_at, updated_at),
        "degraded": "",
    }
    return payload


def unavailable_pick_stats(batch="funnel", group_by="level", date_from=None, date_to=None) -> dict:
    payload = _empty_pick_stats_payload(
        str(batch or "funnel"),
        "month" if str(group_by or "").strip().lower() == "month" else "level",
        "unavailable",
        "选股数据不可读",
        DEGRADED_DB,
    )
    payload["from"] = _iso_date(date_from)
    payload["to"] = _iso_date(date_to)
    return payload


# ---------------------------------------------------------------------------
# 连接包装与快照
# ---------------------------------------------------------------------------


def query_view(
    db_path,
    builder: Callable,
    fallback: Callable,
    *args,
    **kwargs,
) -> dict:
    """打开只读连接执行 builder；库不可读时返回同形状的降级结果。"""
    try:
        with read_only(db_path) as conn:
            return builder(conn, *args, **kwargs)
    except (DatabaseUnavailable, sqlite3.Error, OSError):
        return fallback()


def build_readyz(db_path) -> dict:
    try:
        with read_only(db_path) as conn:
            schema = schema_status(conn)
        return {"db": "ok", "schema": schema["status"]}
    except (DatabaseUnavailable, sqlite3.Error, OSError):
        return {"db": "unavailable", "schema": "not_upgraded"}


def build_snapshot(db_path, trade_date: Optional[str] = None) -> dict:
    """一次连接读出版本号 + overview + positions，供 SSE 广播共享。"""
    trade_date = trade_date or today_shanghai()
    try:
        with read_only(db_path) as conn:
            version = read_version(conn)
            overview = build_overview(conn, trade_date=trade_date)
            positions = build_positions_payload(conn, trade_date=trade_date)
    except (DatabaseUnavailable, sqlite3.Error, OSError):
        return {
            "version": "db_unavailable",
            "overview": unavailable_overview(),
            "positions": unavailable_positions(),
        }
    return {"version": version, "overview": overview, "positions": positions}