# -*- coding: utf-8 -*-
"""资金预算、仓位计算与止盈止损判断。"""

import config


def total_position_cost(state):
    """本地板块持仓总成本，用于总资金上限控制。其他标的池持仓不占用买入预算。"""
    total = 0.0
    for pos in (state.get("positions") or {}).values():
        if pos.get("pool_type") == "other":
            continue
        total += float(pos.get("cost") or 0.0)
    total += pending_buy_cost(state)
    return total


def block_position_cost(state, block_name):
    """某个板块的持仓总成本。"""
    block_name = (block_name or "").upper()
    total = 0.0
    for pos in (state.get("positions") or {}).values():
        if pos.get("pool_type") == "other":
            continue
        if (pos.get("block_name") or "").upper() == block_name:
            total += float(pos.get("cost") or 0.0)
    total += pending_buy_cost(state, block_name)
    return total


def pending_buy_cost(state, block_name=None):
    """已提交但尚未确认成交的买单预估占用资金。"""
    block_name = (block_name or "").upper()
    total = 0.0
    for pending in (state.get("pending_buys") or {}).values():
        if block_name and (pending.get("block_name") or "").upper() != block_name:
            continue
        volume = float(pending.get("expected_volume") or 0.0)
        price = float(pending.get("expected_price") or 0.0)
        total += volume * price
    return total


def block_position_count(state, block_name):
    """某个板块当前持仓只数；其他标的池持仓不计入板块仓位。"""
    block_name = (block_name or "").upper()
    return sum(
        1
        for pos in (state.get("positions") or {}).values()
        if (pos.get("block_name") or "").upper() == block_name
        and pos.get("pool_type") != "other"
    )


def available_cash(account_cash_dict):
    """从掘金账户现金 dict 中读取可用资金。"""
    if not account_cash_dict:
        return 0.0
    for key in ("available", "可用", "nav_available"):
        value = account_cash_dict.get(key)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
    return 0.0


def budget_for_entry(account_cash_dict, state, block_name, block_config, price):
    """计算本次最多可投入的金额。

    优先级：总资金上限 > 板块资金上限 > 单只目标仓位。
    同时不超过账户实际可用资金。
    """
    if price is None or price <= 0:
        return 0.0

    total_used = total_position_cost(state)
    block_used = block_position_cost(state, block_name)

    total_cap = float(block_config.get(
        "total_capital_limit", config.TOTAL_CAPITAL_LIMIT
    ))
    total_cap *= 1.0 - float(config.CASH_BUFFER_RATIO)
    block_cap = float(block_config.get("block_capital_limit", 0.0) or 0.0)
    per_stock = float(block_config.get("per_stock_value", 0.0) or 0.0)

    remaining_total = max(total_cap - total_used, 0.0)
    remaining_block = max(block_cap - block_used, 0.0) if block_cap > 0 else remaining_total
    cash = max(available_cash(account_cash_dict), 0.0)

    budget = min(per_stock, remaining_total, remaining_block, cash)
    if budget <= 0:
        return 0.0
    return budget


def quantity_for_budget(budget, price, max_shares=0, lot_size=100):
    """将买入金额转换为 A 股整手股数。"""
    if budget <= 0 or price <= 0:
        return 0
    shares = int(float(budget) / float(price) // lot_size * lot_size)
    if shares <= 0:
        return 0
    if max_shares and max_shares > 0:
        shares = min(shares, int(max_shares))
    return shares


def should_risk_exit(block_config, entry_price, current_price, peak_price=None):
    """按固定止损、固定止盈、最高点回撤止盈判断是否触发风险卖出。

    返回 (是否卖出, 原因)。触发顺序：止损 > 止盈 > 回撤止盈。
    """
    if entry_price is None or entry_price <= 0 or current_price is None:
        return False, None

    change_pct = (current_price - entry_price) / entry_price * 100.0

    stop_loss_pct = block_config.get("stop_loss_pct")
    if stop_loss_pct is not None and change_pct <= -float(stop_loss_pct):
        return True, "stop_loss"

    take_profit_pct = block_config.get("take_profit_pct")
    if take_profit_pct is not None and change_pct >= float(take_profit_pct):
        return True, "take_profit"

    trailing_pct = block_config.get("trailing_drawdown_pct")
    activate_pct = block_config.get("trailing_activate_at_pct")
    if trailing_pct is not None and peak_price and peak_price > 0:
        peak_change_pct = (peak_price - entry_price) / entry_price * 100.0
        if activate_pct is None or peak_change_pct >= float(activate_pct):
            drawdown_pct = (current_price - peak_price) / peak_price * 100.0
            if drawdown_pct <= -float(trailing_pct):
                return True, "trailing_drawdown"

    return False, None
