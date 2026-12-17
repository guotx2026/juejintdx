# -*- coding: utf-8 -*-
"""均线类信号计算（纯函数，无第三方依赖，可独立单元测试）。

约定：传入的序列必须是"时间升序"的收盘价列表，最后一个元素 = 最新一根。
"""


def sma(values, n, offset=0):
    """n 周期简单均线；offset=0 为最新一根，offset=1 为上一根。数据不足返回 None。"""
    if values is None or n <= 0:
        return None
    end = len(values) - offset
    start = end - n
    if start < 0 or end <= 0:
        return None
    window = values[start:end]
    return float(sum(window)) / float(n)


def is_ma_rising(values, n):
    """均线是否向上（最新一根 > 上一根）。"""
    cur = sma(values, n, 0)
    prev = sma(values, n, 1)
    if cur is None or prev is None:
        return False
    return cur > prev


def golden_cross(values, fast=5, slow=10):
    """fast 均线上穿 slow 均线（金叉），且 fast 自身向上。

    同时要求"5 均线向上金叉 10 均线"，避免用一根走平的快线误判为金叉。
    """
    f_now = sma(values, fast, 0)
    s_now = sma(values, slow, 0)
    f_prev = sma(values, fast, 1)
    s_prev = sma(values, slow, 1)
    if None in (f_now, s_now, f_prev, s_prev):
        return False
    if not (f_prev <= s_prev and f_now > s_now):
        return False
    return f_now > f_prev


def death_cross(values, fast=5, slow=20):
    """fast 均线下穿 slow 均线（死叉）。"""
    f_now = sma(values, fast, 0)
    s_now = sma(values, slow, 0)
    f_prev = sma(values, fast, 1)
    s_prev = sma(values, slow, 1)
    if None in (f_now, s_now, f_prev, s_prev):
        return False
    return f_prev >= s_prev and f_now < s_now


def cross_strength(values, fast=5, slow=10):
    """快慢线相对偏离度，用于多个标的同日触发时排序（值越大越强）。"""
    f = sma(values, fast, 0)
    s = sma(values, slow, 0)
    if f is None or s is None or s == 0:
        return 0.0
    return (f - s) / abs(s)


def to_closes(rows, key="close"):
    """把 list[dict] / DataFrame 统一转为升序收盘价列表。

    - list[dict]：按 eob / created_at / bob 排序（若字段存在）
    - DataFrame：先用 to_dict('records') 转，不引入 pandas 依赖
    """
    if rows is None:
        return []
    if hasattr(rows, "to_dict"):
        try:
            rows = rows.to_dict("records")
        except TypeError:
            rows = rows.to_dict(orient="records")
    if not isinstance(rows, (list, tuple)):
        return []

    for field in ("eob", "created_at", "bob"):
        if rows and isinstance(rows[0], dict) and field in rows[0]:
            try:
                rows = sorted(rows, key=lambda r: r.get(field))
            except TypeError:
                pass
            break

    closes = []
    for row in rows:
        if isinstance(row, dict):
            value = row.get(key)
        else:
            value = row
        if value is None:
            continue
        try:
            closes.append(float(value))
        except (TypeError, ValueError):
            continue
    return closes
