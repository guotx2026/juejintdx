# -*- coding: utf-8 -*-
"""只读服务：把状态库读成页面可直接消费的结构，并统一降级。

所有方法都在读侧现算 ``net_flow / cum_net_flow / adjusted_nav`` 与今日盈亏，
不写回数据库。数据库缺表、缺列、缺 meta 键时返回状态对象，不抛 500、不造数。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Sequence

from . import calibers
from .db import (
    MAX_LIMIT,
    REQUIRED_COLUMNS,
    DatabaseUnavailable,
    connect_ro,
    count_active_flows,
    default_db_path,
    first_trading_date,
    normalize_limit,
    schema_status,
    select_columns,
    table_columns,
    table_exists,
)

SHANGHAI_TZ = timezone(timedelta(hours=8))
CHECK_KEY_PREFIX = "cash_flow_check:"


def today_shanghai() -> str:
    return datetime.now(SHANGHAI_TZ).date().isoformat()


def _result(status: str, message: str, **extra) -> dict:
    result = {"status": status, "message": message}
    result.update(extra)
    return result


def _unavailable(message: str) -> dict:
    return _result(
        "unavailable",
        "数据不可读：%s" % message,
        rows=[],
        base_date=None,
        value=None,
        display="—",
        verification="pending",
        summary={
            "value": None,
            "counted": 0,
            "total": 0,
            "missing_prev_close_count": 0,
            "missing_prev_close_symbols": [],
        },
    )


def _missing_columns(conn: sqlite3.Connection, table: str, required: Sequence[str]) -> list[str]:
    if not table_exists(conn, table):
        return list(required)
    cols = table_columns(conn, table)
    return [name for name in required if name not in cols]


def _not_upgraded(table: str, missing: Sequence[str], **extra) -> dict:
    result = _result(
        "not_upgraded",
        "数据层未升级",
        missing_table=table,
        missing_columns=list(missing),
    )
    result.update(extra)
    return result


# ---------------------------------------------------------------------------
# 基础读取
# ---------------------------------------------------------------------------


def read_meta_json(conn: sqlite3.Connection, key: str) -> dict:
    """读取 meta JSON；区分“表未升级”“键未上报”“值损坏”。"""
    missing = _missing_columns(conn, "meta", ("key", "value"))
    if missing:
        return _result("not_upgraded", "数据层未升级", value=None, missing_columns=missing)
    row = conn.execute(
        "SELECT value FROM meta WHERE key=? LIMIT 1",
        (str(key),),
    ).fetchone()
    if row is None:
        return _result("not_reported", "未上报", value=None, key=key)
    raw = row["value"]
    try:
        return _result("ok", "ok", value=json.loads(raw), key=key)
    except (TypeError, ValueError):
        return _result("not_reported", "未上报：meta 值不是合法 JSON", value=None, key=key)


def read_meta_prefix(conn: sqlite3.Connection, prefix: str, limit: int = 1000) -> dict:
    missing = _missing_columns(conn, "meta", ("key", "value"))
    if missing:
        return _result("not_upgraded", "数据层未升级", values={}, missing_columns=missing)
    limit = normalize_limit(limit, default=1000, maximum=MAX_LIMIT)
    rows = conn.execute(
        "SELECT key, value FROM meta WHERE key LIKE ? ORDER BY key ASC LIMIT ?",
        (str(prefix) + "%", limit),
    ).fetchall()
    values = {}
    for row in rows:
        try:
            values[str(row["key"])] = json.loads(row["value"])
        except (TypeError, ValueError):
            values[str(row["key"])] = None
    return _result("ok", "ok", values=values)


def load_cash_flows(
    conn: sqlite3.Connection,
    after_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = MAX_LIMIT,
) -> dict:
    """读取未删除的出入金流水；``after_date`` 为开区间（用于基准日）。"""
    missing = _missing_columns(conn, "cash_flows", ("trade_date", "direction", "amount"))
    if missing:
        return _not_upgraded("cash_flows", missing, rows=[])
    cols = table_columns(conn, "cash_flows")
    wanted = (
        "trade_date",
        "direction",
        "amount",
        "note",
        "source",
        "source_ref",
        "created_at",
        "deleted_at",
    )
    select = select_columns(conn, "cash_flows", wanted)
    clauses = []
    params: list = []
    if "deleted_at" in cols:
        clauses.append("(deleted_at IS NULL OR deleted_at='')")
    if after_date:
        clauses.append("trade_date > ?")
        params.append(str(after_date))
    if end_date:
        clauses.append("trade_date <= ?")
        params.append(str(end_date))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    limit = normalize_limit(limit, default=MAX_LIMIT, maximum=MAX_LIMIT)
    params.append(limit)
    rows = conn.execute(
        "SELECT %s FROM cash_flows%s ORDER BY trade_date ASC LIMIT ?" % (select, where),
        tuple(params),
    ).fetchall()
    return _result("ok", "ok", rows=[dict(row) for row in rows])


def load_equity_rows(conn: sqlite3.Connection, limit: int = 365) -> dict:
    missing = _missing_columns(conn, "equity", REQUIRED_COLUMNS["equity"])
    if missing:
        return _not_upgraded("equity", missing, rows=[], first_date=None)
    limit = normalize_limit(limit, default=365, maximum=MAX_LIMIT)
    select = select_columns(
        conn,
        "equity",
        ("date", "nav", "available", "market_value", "updated_at"),
    )
    rows = conn.execute(
        "SELECT %s FROM equity WHERE date IS NOT NULL ORDER BY date DESC LIMIT ?" % select,
        (limit,),
    ).fetchall()
    rows = [dict(row) for row in reversed(rows)]
    first_date = first_trading_date(conn)
    if not rows:
        return _result("not_reported", "未上报：尚未记录收盘权益", rows=[], first_date=first_date)
    return _result("ok", "ok", rows=rows, first_date=first_date)


def load_account_row(conn: sqlite3.Connection) -> dict:
    missing = _missing_columns(conn, "account", ("nav",))
    if missing:
        return _not_upgraded("account", missing, row=None)
    cols = table_columns(conn, "account")
    if "id" in cols:
        row = conn.execute("SELECT * FROM account WHERE id=1 LIMIT 1").fetchone()
    else:
        row = conn.execute("SELECT * FROM account LIMIT 1").fetchone()
    if row is None:
        return _result("not_reported", "未上报：账户概览为空", row=None)
    return _result("ok", "ok", row=dict(row))


def load_positions_rows(conn: sqlite3.Connection, limit: int = 500) -> dict:
    missing = _missing_columns(conn, "positions", ("symbol", "volume", "price", "cost"))
    if missing:
        return _not_upgraded("positions", missing, rows=[], columns=[])
    cols = table_columns(conn, "positions")
    wanted = (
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
        "updated_at",
    )
    select = select_columns(conn, "positions", wanted)
    limit = normalize_limit(limit, default=500, maximum=MAX_LIMIT)
    rows = conn.execute(
        "SELECT %s FROM positions ORDER BY symbol ASC LIMIT ?" % select,
        (limit,),
    ).fetchall()
    if not rows:
        return _result("not_reported", "未上报：持仓快照为空", rows=[], columns=sorted(cols))
    return _result("ok", "ok", rows=[dict(row) for row in rows], columns=sorted(cols))


def load_today_buy_avg(conn: sqlite3.Connection, trade_date: str, limit: int = 500) -> dict:
    """当日 BUY 成交均价，用于混合仓今仓成本；缺失时由调用方回退并标记估算。"""
    required = ("ts", "side", "symbol", "price", "volume")
    missing = _missing_columns(conn, "trades", required)
    if missing:
        return _not_upgraded("trades", missing, averages={})
    limit = normalize_limit(limit, default=500, maximum=MAX_LIMIT)
    rows = conn.execute(
        "SELECT symbol, SUM(price * volume) AS amount, SUM(volume) AS volume "
        "FROM trades WHERE UPPER(side)='BUY' AND substr(ts, 1, 10)=? "
        "GROUP BY symbol ORDER BY symbol ASC LIMIT ?",
        (str(trade_date), limit),
    ).fetchall()
    averages = {}
    for row in rows:
        volume = calibers.to_decimal(row["volume"])
        amount = calibers.to_decimal(row["amount"])
        if volume is None or volume <= 0 or amount is None:
            continue
        averages[str(row["symbol"])] = float(amount / volume)
    return _result("ok", "ok", averages=averages)


def _flow_counts(flows: Sequence[dict]) -> dict:
    counts: dict[str, int] = {}
    for flow in flows:
        if calibers.is_deleted(flow):
            continue
        day = calibers.trade_date_text(flow.get("trade_date"))
        if day is not None:
            counts[day] = counts.get(day, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# 组合视图
# ---------------------------------------------------------------------------


def build_equity_view(
    conn: sqlite3.Connection,
    limit: int = 365,
    holidays: Optional[Sequence[date]] = None,
) -> dict:
    """资金曲线数据：每条 equity 带 net_flow / cum_net_flow / adjusted_nav。"""
    equity = load_equity_rows(conn, limit=limit)
    if equity["status"] != "ok":
        result = dict(equity)
        result.setdefault("base_date", None)
        result.setdefault("rows", [])
        result.setdefault("range_return", None)
        result.setdefault("max_drawdown", None)
        result.setdefault("pending_check_dates", [])
        result.setdefault("check_status", equity["status"])
        return result

    missing = _missing_columns(conn, "cash_flows", REQUIRED_COLUMNS["cash_flows"])
    if missing:
        rows = []
        for row in equity["rows"]:
            item = dict(row)
            item.update(
                net_flow=None,
                cum_net_flow=None,
                adjusted_nav=None,
                verification="pending",
                check=None,
                verified=False,
            )
            rows.append(item)
        return _not_upgraded(
            "cash_flows",
            missing,
            base_date=None,
            first_equity_date=equity.get("first_date"),
            rows=rows,
            range_return=None,
            max_drawdown=None,
            check_status="not_upgraded",
            pending_check_dates=[row["date"] for row in rows],
        )

    base = calibers.base_date_for(equity.get("first_date"), holidays)
    if base is None:
        return _result(
            "not_reported",
            "未上报：基准日未建立",
            base_date=None,
            rows=equity["rows"],
            range_return=None,
            max_drawdown=None,
            check_status="not_reported",
            pending_check_dates=[],
        )

    last_date = equity["rows"][-1]["date"]
    flows_result = load_cash_flows(
        conn,
        after_date=base.isoformat(),
        end_date=last_date,
        limit=MAX_LIMIT,
    )
    if flows_result["status"] != "ok":
        result = dict(flows_result)
        result.setdefault("base_date", base.isoformat())
        result.setdefault("rows", [])
        result.setdefault("range_return", None)
        result.setdefault("max_drawdown", None)
        result.setdefault("pending_check_dates", [])
        result.setdefault("check_status", flows_result["status"])
        return result

    flows = flows_result["rows"]
    series = calibers.build_equity_series(equity["rows"], flows, holidays, base_date=base)
    marker_result = read_meta_prefix(conn, CHECK_KEY_PREFIX, limit=MAX_LIMIT)
    markers = marker_result.get("values", {}) if marker_result["status"] == "ok" else {}
    counts = _flow_counts(flows)

    rows = []
    pending_dates = []
    for row in series["rows"]:
        day = row["date"]
        check = markers.get(CHECK_KEY_PREFIX + day)
        verdict = calibers.verification_status(
            check,
            row.get("cum_net_flow"),
            counts.get(day, 0),
        )
        item = dict(row)
        item["check"] = check
        item["verification"] = verdict
        item["verified"] = verdict == "verified"
        rows.append(item)
        if verdict != "verified":
            pending_dates.append(day)

    adjusted_values = [row.get("adjusted_nav") for row in rows]
    range_ret = calibers.range_return(adjusted_values)
    drawdown = calibers.max_drawdown(adjusted_values)
    if drawdown is not None:
        valid_rows = [row for row in rows if row.get("adjusted_nav") is not None]
        peak_index = drawdown.get("peak_index")
        trough_index = drawdown.get("trough_index")
        if peak_index is not None and peak_index < len(valid_rows):
            drawdown["peak_date"] = valid_rows[peak_index]["date"]
        if trough_index is not None and trough_index < len(valid_rows):
            drawdown["trough_date"] = valid_rows[trough_index]["date"]

    if marker_result["status"] == "not_upgraded":
        check_status = "not_upgraded"
        status = "partial"
        message = "数据层未升级：核对标记不可读"
    elif pending_dates:
        check_status = "not_reported"
        status = "partial"
        message = "未上报：净入金口径待核对"
    else:
        check_status = "ok"
        status = "ok"
        message = "ok"

    return _result(
        status,
        message,
        base_date=series.get("base_date"),
        first_equity_date=equity.get("first_date"),
        rows=rows,
        range_return=range_ret,
        max_drawdown=drawdown,
        check_status=check_status,
        pending_check_dates=pending_dates,
        invalid_rows=series.get("invalid_rows", 0),
    )


def build_positions_view(
    conn: sqlite3.Connection,
    trade_date: Optional[str] = None,
    limit: int = 500,
    include_trades: bool = True,
) -> dict:
    """持仓视图：逐行计算今日盈亏，缺复权昨收时置空并标记。"""
    trade_date = trade_date or today_shanghai()
    positions = load_positions_rows(conn, limit=limit)
    if positions["status"] != "ok":
        result = dict(positions)
        result.setdefault("trade_date", trade_date)
        result.setdefault("rows", [])
        result.setdefault("summary", calibers.summarize_position_pnl([]))
        return result

    cols = set(positions.get("columns") or [])
    missing_pnl = [name for name in ("prev_close", "volume_today") if name not in cols]
    if missing_pnl:
        rows = []
        pnl_rows = []
        for row in positions["rows"]:
            pnl_like = {
                "symbol": row.get("symbol"),
                "value": None,
                "missing_prev_close": "prev_close" in missing_pnl,
            }
            pnl_rows.append(pnl_like)
            item = dict(row)
            item.update(
                today_pnl=None,
                today_pnl_pct=None,
                pnl_basis="missing",
                missing_prev_close="prev_close" in missing_pnl,
                prev_volume=None,
                today_volume=None,
                effective_today_cost=None,
                flags=["missing_column:%s" % name for name in missing_pnl],
                pnl_message="数据层未升级：缺少 %s" % "、".join(missing_pnl),
            )
            rows.append(item)
        summary = calibers.summarize_position_pnl(pnl_rows)
        return _not_upgraded(
            "positions",
            missing_pnl,
            trade_date=trade_date,
            rows=rows,
            summary=summary,
        )

    avg_result = (
        load_today_buy_avg(conn, trade_date)
        if include_trades
        else _result("ok", "ok", averages={})
    )
    averages = avg_result.get("averages", {}) if avg_result["status"] == "ok" else {}

    rows = []
    pnl_rows = []
    partial = False
    incomplete = False
    for row in positions["rows"]:
        symbol = str(row.get("symbol") or "").strip()
        pnl = calibers.position_today_pnl(row, averages.get(symbol))
        pnl_rows.append(pnl)
        item = dict(row)
        item.update(
            today_pnl=pnl["value"],
            today_pnl_pct=pnl["pct"],
            pnl_basis=pnl["pnl_basis"],
            missing_prev_close=pnl["missing_prev_close"],
            prev_volume=pnl["prev_volume"],
            today_volume=pnl["today_volume"],
            effective_today_cost=pnl["today_cost"],
            flags=pnl["flags"],
            pnl_message=pnl["message"],
        )
        rows.append(item)
        if pnl["missing_prev_close"] or pnl["pnl_basis"] == "estimated":
            partial = True
        elif pnl["value"] is None:
            incomplete = True

    summary = calibers.summarize_position_pnl(pnl_rows)
    if partial:
        if summary["missing_prev_close_count"] > 0:
            message = "部分持仓缺少复权昨收，今日盈亏显示—"
        else:
            message = "部分今仓成本为估算"
        status = "partial"
    elif incomplete:
        status = "partial"
        message = "部分持仓数据不完整，今日盈亏显示—"
    else:
        status = "ok"
        message = "ok"

    return _result(
        status,
        message,
        trade_date=trade_date,
        rows=rows,
        summary=summary,
        trades_avg_status=avg_result["status"],
    )


def build_account_today_pnl(
    conn: sqlite3.Connection,
    trade_date: Optional[str] = None,
    limit: int = 365,
) -> dict:
    """账户级今日盈亏：当前 adjusted_nav − 上一交易日 adjusted_nav。"""
    trade_date = trade_date or today_shanghai()
    account = load_account_row(conn)
    if account["status"] != "ok":
        result = dict(account)
        result.setdefault("trade_date", trade_date)
        result.setdefault("value", None)
        result.setdefault("display", "—")
        result.setdefault("verification", "pending")
        return result

    account_row = account["row"] or {}
    nav = calibers.to_decimal(account_row.get("nav"))
    if nav is None or nav <= 0:
        return _result(
            "not_reported",
            "未上报：账户权益为空",
            trade_date=trade_date,
            value=None,
            display="—",
            verification="pending",
        )

    equity = build_equity_view(conn, limit=limit)
    if equity["status"] in ("unavailable", "not_upgraded", "not_reported"):
        result = dict(equity)
        result.setdefault("trade_date", trade_date)
        result.setdefault("value", None)
        result.setdefault("display", "—")
        result.setdefault("verification", "pending")
        return result

    base_date = equity.get("base_date")
    if base_date is None:
        return _result(
            "not_reported",
            "未上报：基准日未建立",
            trade_date=trade_date,
            value=None,
            display="—",
            verification="pending",
        )

    flows_result = load_cash_flows(
        conn,
        after_date=base_date,
        end_date=trade_date,
        limit=MAX_LIMIT,
    )
    if flows_result["status"] != "ok":
        result = dict(flows_result)
        result.setdefault("trade_date", trade_date)
        result.setdefault("value", None)
        result.setdefault("display", "—")
        result.setdefault("verification", "pending")
        return result

    flows = flows_result["rows"]
    marker = read_meta_json(conn, CHECK_KEY_PREFIX + trade_date)
    check = marker.get("value") if marker["status"] == "ok" else None

    result = calibers.account_today_pnl(
        nav,
        trade_date,
        equity["rows"],
        flows,
        base_date,
        check,
    )
    result.update(
        {
            "nav": calibers.money(nav),
            "available": account_row.get("available"),
            "market_value": account_row.get("market_value"),
            "account_updated_at": account_row.get("updated_at"),
            "net_flow": calibers.net_flow(flows, trade_date),
            "base_date": base_date,
            "equity_status": equity["status"],
            "check_status": marker["status"],
        }
    )
    if marker["status"] == "not_upgraded":
        result["status"] = "not_upgraded"
        result["message"] = "数据层未升级：核对标记不可读"
    return result


def get_cash_flow_check(conn: sqlite3.Connection, trade_date: str) -> dict:
    """核对标记 + 当前流水复算结果；标记缺失或流水变动时返回待核对。"""
    missing = _missing_columns(conn, "cash_flows", REQUIRED_COLUMNS["cash_flows"])
    if missing:
        return _not_upgraded(
            "cash_flows",
            missing,
            trade_date=trade_date,
            verification="pending",
            marker=None,
            current_rows=None,
            cum_net_flow=None,
            base_date=None,
        )

    marker = read_meta_json(conn, CHECK_KEY_PREFIX + str(trade_date))
    check = marker.get("value") if marker["status"] == "ok" else None
    current_rows = count_active_flows(conn, str(trade_date))

    first_date = first_trading_date(conn)
    base = calibers.base_date_for(first_date)
    if base is None:
        return _result(
            "not_reported",
            "未上报：基准日未建立",
            trade_date=trade_date,
            verification="pending",
            marker=check,
            current_rows=current_rows,
            cum_net_flow=None,
            base_date=None,
        )

    flows_result = load_cash_flows(
        conn,
        after_date=base.isoformat(),
        end_date=str(trade_date),
        limit=MAX_LIMIT,
    )
    if flows_result["status"] != "ok":
        result = dict(flows_result)
        result.setdefault("trade_date", trade_date)
        result.setdefault("verification", "pending")
        result.setdefault("marker", check)
        result.setdefault("current_rows", current_rows)
        result.setdefault("cum_net_flow", None)
        result.setdefault("base_date", base.isoformat())
        return result

    cum = calibers.cum_net_flow(flows_result["rows"], trade_date, base)
    verdict = calibers.verification_status(check, cum, current_rows)
    if marker["status"] == "not_upgraded":
        status = "not_upgraded"
        message = "数据层未升级"
    elif verdict == "verified":
        status = "ok"
        message = "已核对"
    else:
        status = "not_reported"
        message = "未上报：净入金口径待核对"

    return _result(
        status,
        message,
        trade_date=trade_date,
        verification=verdict,
        marker=check,
        current_rows=current_rows,
        cum_net_flow=cum,
        base_date=base.isoformat(),
    )


class ReadOnlyStore:
    """面向 Web 层的只读入口；数据库不可读时统一返回 unavailable。"""

    def __init__(self, db_path: Optional[Path | str] = None):
        self.db_path = str(Path(db_path or default_db_path()).expanduser())
        self.conn: Optional[sqlite3.Connection] = None
        self.error: Optional[str] = None

    def open(self) -> "ReadOnlyStore":
        if self.conn is None:
            try:
                self.conn = connect_ro(self.db_path)
                self.error = None
            except (DatabaseUnavailable, sqlite3.Error, OSError) as exc:
                self.error = str(exc)
        return self

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self) -> "ReadOnlyStore":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _call(self, func, *args, **kwargs) -> dict:
        if self.conn is None:
            self.open()
        if self.conn is None:
            return _unavailable(self.error or "状态库不可读")
        try:
            return func(self.conn, *args, **kwargs)
        except sqlite3.Error as exc:
            return _unavailable(str(exc))

    def schema(self) -> dict:
        return self._call(schema_status)

    def equity_view(self, limit: int = 365) -> dict:
        return self._call(build_equity_view, limit=limit)

    def positions_view(self, trade_date: Optional[str] = None, limit: int = 500) -> dict:
        return self._call(build_positions_view, trade_date=trade_date, limit=limit)

    def account_today_pnl(self, trade_date: Optional[str] = None) -> dict:
        return self._call(build_account_today_pnl, trade_date=trade_date)

    def cash_flow_check(self, trade_date: str) -> dict:
        return self._call(get_cash_flow_check, trade_date=trade_date)

    def cash_flows(self, after_date: Optional[str] = None, end_date: Optional[str] = None) -> dict:
        return self._call(load_cash_flows, after_date=after_date, end_date=end_date)
