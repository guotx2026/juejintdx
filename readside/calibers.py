# -*- coding: utf-8 -*-
"""净入金口径与今日盈亏计算（全部在读侧现算，不写回数据库）。

口径来源：docs/product/v0.1/requirements.md §5、FR-A7、FR-B1、FR-B7。

关键约定：
* 基准日 = 首个 equity 记录日的前一交易日；基准日当天及之前的流水不追溯。
* ``net_flow = ΣDEPOSIT − ΣWITHDRAW``，``cum_net_flow`` 从基准日之后累计。
* ``adjusted_nav = nav − cum_net_flow``。
* 缺 ``prev_close`` 且昨仓量 > 0 时，持仓今日盈亏返回 None 并标记，
  绝不拿成本价替代。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable, List, Optional, Sequence

MONEY_QUANT = Decimal("0.01")
CHECK_TOLERANCE = Decimal("0.01")
DIRECTIONS = ("DEPOSIT", "WITHDRAW")


def to_decimal(value) -> Optional[Decimal]:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None


def money(value) -> Optional[float]:
    """金额统一保留 2 位小数；None 原样返回，不造数。"""
    dec = to_decimal(value)
    if dec is None:
        return None
    return float(dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))


def parse_trade_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def trade_date_text(value) -> Optional[str]:
    parsed = parse_trade_date(value)
    return parsed.isoformat() if parsed else None


def previous_trading_day(day: date, holidays: Optional[Iterable[date]] = None) -> date:
    """上一交易日（按周一至周五；可选传入节假日集合）。

    v0.1 没有交易日历数据源，周末规则已覆盖大部分场景；如后续接入
    节假日表，通过 ``holidays`` 参数传入即可。
    """
    holiday_set = set(holidays or ())
    cursor = day - timedelta(days=1)
    while cursor.weekday() >= 5 or cursor in holiday_set:
        cursor -= timedelta(days=1)
    return cursor


def base_date_for(first_equity_date, holidays: Optional[Iterable[date]] = None) -> Optional[date]:
    first = parse_trade_date(first_equity_date)
    if first is None:
        return None
    return previous_trading_day(first, holidays)


def is_deleted(flow: dict) -> bool:
    value = flow.get("deleted_at")
    return value is not None and str(value).strip() != ""


def flow_signed_amount(flow: dict) -> Optional[Decimal]:
    """入金为正、出金为负；方向或金额非法时返回 None（不猜测）。"""
    amount = to_decimal(flow.get("amount"))
    direction = str(flow.get("direction") or "").strip().upper()
    if amount is None or amount <= 0:
        return None
    if direction == "DEPOSIT":
        return amount
    if direction == "WITHDRAW":
        return -amount
    return None


def net_flow(flows: Sequence[dict], trade_date) -> float:
    """某交易日净入金；无效流水直接跳过，不按 0 猜测方向。"""
    target = parse_trade_date(trade_date)
    if target is None:
        return 0.0
    total = Decimal("0")
    for flow in flows:
        if is_deleted(flow):
            continue
        if parse_trade_date(flow.get("trade_date")) != target:
            continue
        signed = flow_signed_amount(flow)
        if signed is not None:
            total += signed
    return money(total) or 0.0


def cum_net_flow(flows: Sequence[dict], trade_date, base_date) -> Optional[float]:
    """基准日之后至目标日的累计净入金；基准日未知时返回 None。"""
    target = parse_trade_date(trade_date)
    base = parse_trade_date(base_date)
    if target is None or base is None:
        return None
    total = Decimal("0")
    for flow in flows:
        if is_deleted(flow):
            continue
        flow_date = parse_trade_date(flow.get("trade_date"))
        if flow_date is None or flow_date <= base or flow_date > target:
            continue
        signed = flow_signed_amount(flow)
        if signed is not None:
            total += signed
    return money(total)


def adjusted_nav(nav, cum: Optional[float]) -> Optional[float]:
    """调整后权益 = 原始 nav − 累计净入金。"""
    nav_dec = to_decimal(nav)
    cum_dec = to_decimal(cum)
    if nav_dec is None or cum_dec is None:
        return None
    return money(nav_dec - cum_dec)


def build_equity_series(
    equity_rows: Sequence[dict],
    flows: Sequence[dict],
    holidays: Optional[Iterable[date]] = None,
    base_date=None,
) -> dict:
    """按日期升序计算每条权益的 net_flow / cum_net_flow / adjusted_nav。

    ``base_date`` 可显式传入全局基准日；窗口只截取最近 N 天时，
    必须传全局基准日，否则会漏算窗口起点之前的流水。
    """
    normalized: List[tuple[date, dict]] = []
    invalid_rows = 0
    for row in equity_rows:
        day = parse_trade_date(row.get("date"))
        if day is None:
            invalid_rows += 1
            continue
        normalized.append((day, row))
    normalized.sort(key=lambda item: item[0])

    if not normalized:
        return {"base_date": None, "rows": [], "invalid_rows": invalid_rows}

    explicit_base = parse_trade_date(base_date) if base_date is not None else None
    base = explicit_base or previous_trading_day(normalized[0][0], holidays)

    flow_entries: List[tuple[date, Decimal]] = []
    for flow in flows:
        if is_deleted(flow):
            continue
        flow_date = parse_trade_date(flow.get("trade_date"))
        signed = flow_signed_amount(flow)
        if flow_date is None or signed is None:
            continue
        flow_entries.append((flow_date, signed))
    flow_entries.sort(key=lambda item: item[0])

    rows: List[dict] = []
    cursor = 0
    running = Decimal("0")
    for day, source in normalized:
        day_net = Decimal("0")
        while cursor < len(flow_entries) and flow_entries[cursor][0] <= day:
            flow_date, signed = flow_entries[cursor]
            if flow_date > base:
                running += signed
                if flow_date == day:
                    day_net += signed
            cursor += 1

        item = dict(source)
        item["date"] = day.isoformat()
        item["nav"] = money(source.get("nav"))
        item["net_flow"] = money(day_net)
        item["cum_net_flow"] = money(running)
        item["adjusted_nav"] = adjusted_nav(source.get("nav"), money(running))
        rows.append(item)

    return {"base_date": base.isoformat(), "rows": rows, "invalid_rows": invalid_rows}


def verification_status(
    check: Optional[dict],
    computed_cum: Optional[float],
    computed_rows: Optional[int] = None,
) -> str:
    """核对标记与当前流水复算值的比较结果（同时比对 rows 与 cum）。"""
    if not isinstance(check, dict):
        return "pending"
    recorded = to_decimal(check.get("cum_net_flow"))
    current = to_decimal(computed_cum)
    if recorded is None or current is None:
        return "pending"
    if computed_rows is not None and check.get("rows") is not None:
        try:
            if int(check.get("rows")) != int(computed_rows):
                return "mismatch"
        except (TypeError, ValueError):
            return "mismatch"
    if abs(recorded - current) <= CHECK_TOLERANCE:
        return "verified"
    return "mismatch"


def _last_equity_before(series: Sequence[dict], target: date) -> Optional[dict]:
    candidate = None
    candidate_day = None
    for row in series:
        day = parse_trade_date(row.get("date"))
        if day is None or day >= target:
            continue
        if candidate_day is None or day > candidate_day:
            candidate = row
            candidate_day = day
    return candidate


def account_today_pnl(
    current_nav,
    current_date,
    equity_series: Sequence[dict],
    flows: Sequence[dict],
    base_date,
    check: Optional[dict] = None,
) -> dict:
    """账户级今日盈亏 = 当前 adjusted_nav − 上一交易日 adjusted_nav。

    返回中保留 ``value`` 供排查；当核对标记缺失或不一致时，
    ``display`` 为“待核对”，不静默按 0 处理。
    """
    target = parse_trade_date(current_date)
    if target is None:
        return {
            "status": "not_reported",
            "message": "未上报：缺少有效日期",
            "display": "—",
            "value": None,
            "pct": None,
            "verification": "pending",
        }

    nav_dec = to_decimal(current_nav)
    if nav_dec is None:
        return {
            "status": "not_reported",
            "message": "未上报：账户权益为空",
            "display": "—",
            "value": None,
            "pct": None,
            "verification": "pending",
        }

    prev_row = _last_equity_before(equity_series, target)
    if prev_row is None:
        return {
            "status": "no_prev_day",
            "message": "无上一交易日数据",
            "display": "—",
            "value": None,
            "pct": None,
            "verification": "pending",
            "trade_date": target.isoformat(),
            "previous_trade_date": None,
            "current_adjusted_nav": None,
            "previous_adjusted_nav": None,
            "cum_net_flow": None,
        }

    cum = cum_net_flow(flows, target, base_date)
    if cum is None:
        return {
            "status": "not_reported",
            "message": "未上报：基准日未建立",
            "display": "—",
            "value": None,
            "pct": None,
            "verification": "pending",
            "trade_date": target.isoformat(),
            "previous_trade_date": prev_row.get("date"),
            "previous_adjusted_nav": prev_row.get("adjusted_nav"),
            "current_adjusted_nav": None,
            "cum_net_flow": None,
        }

    current_adjusted = adjusted_nav(nav_dec, cum)
    prev_adjusted = to_decimal(prev_row.get("adjusted_nav"))
    if current_adjusted is None or prev_adjusted is None:
        return {
            "status": "not_upgraded",
            "message": "数据层未升级",
            "display": "—",
            "value": None,
            "pct": None,
            "verification": "pending",
            "trade_date": target.isoformat(),
            "previous_trade_date": prev_row.get("date"),
            "previous_adjusted_nav": prev_row.get("adjusted_nav"),
            "current_adjusted_nav": current_adjusted,
            "cum_net_flow": cum,
        }

    value = money(Decimal(str(current_adjusted)) - prev_adjusted)
    pct = None
    if prev_adjusted > 0 and value is not None:
        pct = value / float(prev_adjusted)
    verdict = verification_status(check, cum)
    verified = verdict == "verified"

    return {
        "status": "ok" if verified else "not_reported",
        "message": "ok" if verified else "未上报：净入金口径待核对",
        "display": value if verified else "待核对",
        "value": value,
        "pct": pct,
        "verification": verdict,
        "trade_date": target.isoformat(),
        "previous_trade_date": prev_row.get("date"),
        "current_adjusted_nav": current_adjusted,
        "previous_adjusted_nav": money(prev_adjusted),
        "cum_net_flow": cum,
    }


def position_today_pnl(position: dict, today_buy_avg=None) -> dict:
    """持仓级今日盈亏：昨仓用复权昨收，今仓用今日成本。"""
    symbol = str(position.get("symbol") or "").strip()
    result = {
        "symbol": symbol,
        "value": None,
        "pct": None,
        "pnl_basis": "actual",
        "missing_prev_close": False,
        "flags": [],
        "prev_volume": 0,
        "today_volume": 0,
        "prev_close": None,
        "today_cost": None,
        "prev_pnl": None,
        "today_pnl": None,
        "base": None,
        "message": "ok",
    }

    try:
        total_volume = max(0, int(float(position.get("volume") or 0)))
    except (TypeError, ValueError):
        result["flags"].append("invalid_volume")
        result["pnl_basis"] = "missing"
        result["message"] = "持仓量无效"
        return result

    try:
        today_volume = max(0, int(float(position.get("volume_today") or 0)))
    except (TypeError, ValueError):
        today_volume = 0
    today_volume = min(today_volume, total_volume)
    prev_volume = total_volume - today_volume

    price = to_decimal(position.get("price"))
    cost = to_decimal(position.get("cost"))
    prev_close = to_decimal(position.get("prev_close"))
    today_cost_column = to_decimal(position.get("today_cost"))
    today_buy_avg_dec = to_decimal(today_buy_avg)

    result["prev_volume"] = prev_volume
    result["today_volume"] = today_volume
    result["prev_close"] = money(prev_close)

    if total_volume <= 0:
        result["value"] = 0.0
        result["message"] = "空仓"
        return result

    if price is None:
        result["flags"].append("missing_price")
        result["pnl_basis"] = "missing"
        result["message"] = "缺少现价"
        return result

    # 昨仓存在但缺复权昨收：整行今日盈亏置空，绝不回退成本价。
    if prev_volume > 0 and (prev_close is None or prev_close <= 0):
        result["missing_prev_close"] = True
        result["flags"].append("missing_prev_close")
        result["pnl_basis"] = "missing"
        result["message"] = "缺少复权昨收，今日盈亏显示—"
        return result

    today_cost = None
    basis = "actual"
    if today_volume > 0:
        if prev_volume == 0:
            # 纯今仓：今日成本取持仓成本。
            today_cost = cost
        elif today_cost_column is not None and today_cost_column > 0:
            today_cost = today_cost_column
        elif today_buy_avg_dec is not None and today_buy_avg_dec > 0:
            today_cost = today_buy_avg_dec
        elif cost is not None:
            # 混合仓拿不到当日 BUY 均价：回退持仓成本并显式标记估算。
            today_cost = cost
            basis = "estimated"
        else:
            result["flags"].append("missing_today_cost")
            result["pnl_basis"] = "missing"
            result["message"] = "缺少今仓成本"
            return result

        if today_cost is None or today_cost <= 0:
            result["flags"].append("missing_today_cost")
            result["pnl_basis"] = "missing"
            result["message"] = "缺少今仓成本"
            return result

    prev_pnl = Decimal("0")
    if prev_volume > 0:
        prev_pnl = (price - prev_close) * prev_volume
    today_pnl_part = Decimal("0")
    if today_volume > 0:
        today_pnl_part = (price - today_cost) * today_volume

    base = Decimal("0")
    if prev_volume > 0:
        base += prev_close * prev_volume
    if today_volume > 0:
        base += today_cost * today_volume

    value_dec = prev_pnl + today_pnl_part
    result.update(
        {
            "value": money(value_dec),
            "pct": (float(value_dec) / float(base)) if base > 0 else None,
            "pnl_basis": basis,
            "today_cost": money(today_cost),
            "prev_pnl": money(prev_pnl),
            "today_pnl": money(today_pnl_part),
            "base": money(base),
            "message": "今仓成本估算" if basis == "estimated" else "ok",
        }
    )
    if basis == "estimated":
        result["flags"].append("estimated_today_cost")
    return result


def summarize_position_pnl(rows: Sequence[dict]) -> dict:
    """持仓今日盈亏合计；缺昨收的行不计入合计，只计数。"""
    total = Decimal("0")
    missing = 0
    counted = 0
    missing_symbols: List[str] = []
    for row in rows:
        value = row.get("value")
        if value is None:
            if row.get("missing_prev_close"):
                missing += 1
                missing_symbols.append(str(row.get("symbol") or ""))
            continue
        counted += 1
        total += to_decimal(value) or Decimal("0")
    return {
        "value": money(total),
        "counted": counted,
        "total": len(rows),
        "missing_prev_close_count": missing,
        "missing_prev_close_symbols": missing_symbols,
    }


def range_return(adjusted_values: Sequence[Optional[float]]) -> Optional[float]:
    """区间收益 = 末条 adjusted_nav / 首条 adjusted_nav − 1。"""
    values = [to_decimal(value) for value in adjusted_values if value is not None]
    values = [value for value in values if value is not None]
    if len(values) < 2 or values[0] <= 0:
        return None
    return float(values[-1] / values[0] - 1)


def max_drawdown(adjusted_values: Sequence[Optional[float]]) -> Optional[dict]:
    """区间最大回撤（负数），不足 2 个有效点返回 None。"""
    values = [to_decimal(value) for value in adjusted_values if value is not None]
    values = [value for value in values if value is not None]
    if len(values) < 2:
        return None

    peak = values[0]
    peak_index = 0
    worst = Decimal("0")
    worst_peak_index = 0
    worst_trough_index = 0
    for index, value in enumerate(values):
        if value > peak:
            peak = value
            peak_index = index
        if peak > 0:
            drawdown = value / peak - 1
            if drawdown < worst:
                worst = drawdown
                worst_peak_index = peak_index
                worst_trough_index = index

    return {
        "value": float(worst),
        "peak_index": worst_peak_index,
        "trough_index": worst_trough_index,
        "peak": money(values[worst_peak_index]),
        "trough": money(values[worst_trough_index]),
    }
