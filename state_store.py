# -*- coding: utf-8 -*-
"""持仓元数据持久化。

掘金账户本身能查到持仓，但无法直接知道“该持仓来自哪个通达信板块”。
本模块把持仓与来源板块、当时的策略参数快照保存在 state.json 中，
策略重启后仍能按买入时所属板块的参数管理卖出、止盈止损。
"""

import datetime
import json
import os
import threading

import config

_lock = threading.RLock()


def _empty_state():
    return {
        "version": 1,
        "updated_at": None,
        "positions": {},
        "daily": {},
    }


def _normalize_state(state):
    """把历史状态中的空字段统一成 dict，兼容旧版或手工编辑产生的 null。"""
    for key in ("positions", "daily", "pending_buys"):
        if not isinstance(state.get(key), dict):
            state[key] = {}


def load_state():
    """从磁盘读取状态；文件缺失或损坏时返回空状态。"""
    with _lock:
        if not os.path.exists(config.STATE_FILE):
            return _empty_state()
        try:
            with open(config.STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                return _empty_state()
            _normalize_state(state)
            return state
        except Exception as exc:  # noqa: BLE001
            print("[state_store] 读取状态失败，使用空状态: {}".format(exc))
            return _empty_state()


def save_state(state):
    """原子写入状态文件，降低交易中断时文件损坏的概率。"""
    with _lock:
        state = state or _empty_state()
        state["updated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tmp_path = config.STATE_FILE + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, config.STATE_FILE)
        except Exception as exc:  # noqa: BLE001
            print("[state_store] 保存状态失败: {}".format(exc))


def position_snapshot(block_name, block_config, pool_type="block"):
    """复制与持仓管理相关的板块参数，并记录持仓来源类型。"""
    keys = (
        "max_positions",
        "per_stock_value",
        "block_capital_limit",
        "entry_type",
        "entry_params",
        "exit_type",
        "exit_params",
        "stop_loss_pct",
        "take_profit_pct",
        "trailing_drawdown_pct",
        "trailing_activate_at_pct",
    )
    return {
        "block_name": (block_name or "").upper(),
        "pool_type": pool_type,
        "params": {key: block_config.get(key) for key in keys},
    }


def get_position(state, symbol):
    """返回 symbol 的本地持仓元数据，不存在返回 None。"""
    positions = state.get("positions")
    if not isinstance(positions, dict):
        return None
    return positions.get(symbol)


def set_position(state, symbol, position):
    """写入或更新 symbol 的本地持仓元数据。"""
    positions = state.get("positions")
    if not isinstance(positions, dict):
        positions = {}
        state["positions"] = positions
    positions[symbol] = position


def remove_position(state, symbol):
    """删除 symbol 的本地持仓元数据。"""
    positions = state.get("positions")
    if isinstance(positions, dict):
        positions.pop(symbol, None)


def update_peak_price(state, symbol, price):
    """更新持仓以来最高价。"""
    pos = get_position(state, symbol)
    if pos is None:
        return
    if not pos.get("peak_price") or price > pos["peak_price"]:
        pos["peak_price"] = price


def today_key():
    """返回本地交易日/自然日字符串。"""
    return datetime.date.today().strftime("%Y-%m-%d")


def daily_counter(state, key):
    """返回当日某指标计数。"""
    daily = state.get("daily")
    if not isinstance(daily, dict):
        return 0
    day = daily.get(today_key())
    if not isinstance(day, dict):
        return 0
    return day.get(key, 0)


def increment_daily_counter(state, key, amount=1):
    """增加当日某指标计数。"""
    day = today_key()
    daily = state.get("daily")
    if not isinstance(daily, dict):
        daily = {}
        state["daily"] = daily
    day_data = daily.get(day)
    if not isinstance(day_data, dict):
        day_data = {}
        daily[day] = day_data
    daily[day][key] = daily[day].get(key, 0) + amount
    return daily[day][key]


def reset_daily_counters_if_new_day(state):
    """自然日切换时清理旧日计数。"""
    daily = state.get("daily")
    if not isinstance(daily, dict):
        daily = {}
        state["daily"] = daily
    today = today_key()
    old_keys = [key for key in daily if key != today]
    for key in old_keys:
        daily.pop(key, None)
