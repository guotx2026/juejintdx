# -*- coding: utf-8 -*-
"""入场、出场信号及行情历史管理。

掘金 on_bar(context, bars) 中 bars 为 list，每项通常包含：
symbol、open、high、low、close、volume、amount、pre_close、bob、eob 等。
"""


class BarHistory(object):
    """维护 symbol 到 bar 列表的内存行情历史，用于计算均线/突破。"""

    def __init__(self, max_bars=500):
        self.max_bars = max_bars
        self.data = {}

    def update(self, bar):
        """把一根新 bar 写入历史，按 eob 去重。"""
        symbol = bar.get("symbol")
        if not symbol:
            return
        records = self.data.setdefault(symbol, [])
        eob = bar.get("eob")
        if eob and records and records[-1].get("eob") == eob:
            records[-1] = dict(bar)
        else:
            records.append(dict(bar))
        if len(records) > self.max_bars:
            del records[: len(records) - self.max_bars]

    def get(self, symbol):
        return self.data.get(symbol, [])


def _float(value):
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def closes(records):
    """提取 close 序列，跳过无效值。"""
    result = []
    for bar in records:
        value = _float(bar.get("close"))
        if value is not None:
            result.append(value)
    return result


def _sma(values, window):
    """简单移动平均；数据不足返回 None。"""
    values = values or []
    window = int(window)
    if window <= 0 or len(values) < window:
        return None
    segment = values[-window:]
    if len(segment) == 0:
        return None
    return sum(segment) / float(len(segment))


def _previous(values, offset=1):
    """从尾部取第 offset 个历史值，不足返回 None。"""
    values = values or []
    if len(values) <= offset:
        return None
    return values[-1 - offset]


def latest_bar(records):
    if not records:
        return None
    return records[-1]


def calc_indicators(records, block_config):
    """根据当前板块配置计算入场/出场所需指标。"""
    entry_type = block_config.get("entry_type")
    exit_type = block_config.get("exit_type")
    entry_params = block_config.get("entry_params") or {}
    exit_params = block_config.get("exit_params") or {}

    close_series = closes(records)
    result = {
        "close_series": close_series,
        "entry_type": entry_type,
        "exit_type": exit_type,
    }

    if entry_type == "ma_cross" or exit_type == "ma_cross_reverse":
        fast = entry_params.get("fast_window", exit_params.get("fast_window", 5))
        slow = entry_params.get("slow_window", exit_params.get("slow_window", 20))
        result["fast_window"] = fast
        result["slow_window"] = slow
        result["fast_ma"] = _sma(close_series, fast)
        result["slow_ma"] = _sma(close_series, slow)
        result["prev_fast_ma"] = _sma(close_series[:-1], fast)
        result["prev_slow_ma"] = _sma(close_series[:-1], slow)

    if entry_type == "breakout":
        window = entry_params.get("breakout_window", 20)
        result["breakout_window"] = window
        highs = []
        for bar in records[:-1]:
            value = _float(bar.get("high"))
            if value is not None:
                highs.append(value)
        result["previous_high"] = max(highs[-window:]) if highs else None

    return result


def entry_signal(records, block_config):
    """判断是否触发入场信号。"""
    entry_type = block_config.get("entry_type")
    entry_params = block_config.get("entry_params") or {}
    bar = latest_bar(records)
    if bar is None:
        return False, "no_bar"

    indicators = calc_indicators(records, block_config)

    if entry_type == "ma_cross":
        fast_ma = indicators.get("fast_ma")
        slow_ma = indicators.get("slow_ma")
        prev_fast = indicators.get("prev_fast_ma")
        prev_slow = indicators.get("prev_slow_ma")
        if None in (fast_ma, slow_ma, prev_fast, prev_slow):
            return False, "insufficient_data"
        if prev_fast <= prev_slow and fast_ma > slow_ma:
            return True, "ma_cross"
        return False, "no_signal"

    if entry_type == "pct_change":
        close = _float(bar.get("close"))
        pre_close = _float(bar.get("pre_close"))
        if close is None or pre_close is None or pre_close <= 0:
            return False, "insufficient_data"
        pct = (close - pre_close) / pre_close * 100.0
        threshold = entry_params.get("pct_change", 3.0)
        if pct >= float(threshold):
            return True, "pct_change"
        return False, "no_signal"

    if entry_type == "breakout":
        close = _float(bar.get("close"))
        previous_high = indicators.get("previous_high")
        if close is None or previous_high is None:
            return False, "insufficient_data"
        if close > previous_high:
            return True, "breakout"
        return False, "no_signal"

    return False, "unsupported_entry_type"


def exit_signal(records, block_config):
    """判断是否触发策略出场信号（不含止盈止损）。"""
    exit_type = block_config.get("exit_type")
    exit_params = block_config.get("exit_params") or {}
    bar = latest_bar(records)
    if bar is None:
        return False, "no_bar"

    indicators = calc_indicators(records, block_config)

    if exit_type == "ma_cross_reverse":
        fast_ma = indicators.get("fast_ma")
        slow_ma = indicators.get("slow_ma")
        prev_fast = indicators.get("prev_fast_ma")
        prev_slow = indicators.get("prev_slow_ma")
        if None in (fast_ma, slow_ma, prev_fast, prev_slow):
            return False, "insufficient_data"
        if prev_fast >= prev_slow and fast_ma < slow_ma:
            return True, "ma_cross_reverse"
        return False, "no_signal"

    if exit_type == "pct_drop":
        close = _float(bar.get("close"))
        pre_close = _float(bar.get("pre_close"))
        if close is None or pre_close is None or pre_close <= 0:
            return False, "insufficient_data"
        pct = (close - pre_close) / pre_close * 100.0
        threshold = exit_params.get("pct_drop", -3.0)
        if pct <= float(threshold):
            return True, "pct_drop"
        return False, "no_signal"

    if exit_type == "signal_only":
        return False, "signal_only"

    return False, "unsupported_exit_type"


def is_filtered_by_name(bar, block_config):
    """按名称过滤 ST 等标的。bar 中无名称字段时默认不过滤。"""
    if not block_config.get("filter_st", False):
        return False
    for key in ("sec_name", "name", "symbol_name"):
        name = bar.get(key)
        if name:
            return "ST" in str(name).upper()
    return False
