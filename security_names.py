# -*- coding: utf-8 -*-
"""证券名称缓存：策略盘前写 meta，读侧只读 meta，两边共用解析规则。

缓存结构（meta.security_names）::

    {
      "names": {"SHSE.600000": "浦发银行"},
      "date": "2026-12-18",
      "updated_at": "2026-12-18 09:15:03",
      "missing": 0
    }

兼容老库：键不存在、值不是 dict、或早期格式直接把 ``{symbol: name}`` 当值
存储时，都按“没有名称”处理，不抛异常；页面自行回落成“代码（未同步）”。
"""

META_KEY = "security_names"
UNSYNCED_SUFFIX = "（未同步）"

# 行情接口偶尔返回这些占位值，不能当名称展示
_INVALID_NAMES = {"-", "--", "none", "null", "nan", "undefined"}
_META_FIELDS = {"names", "date", "updated_at", "missing"}


def clean_name(value):
    """名称清洗：只接受字符串；去空白，占位值返回空串。"""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return "" if text.lower() in _INVALID_NAMES else text


def normalize_records(records):
    """把行情接口返回的标的列表转成 ``{symbol: 名称}``。

    兼容 dict 与对象两种返回；名称字段优先 ``sec_name``，其次 ``name``，
    再兼容嵌套在 ``info`` 里的旧结构。
    """
    names = {}
    for raw in records or []:
        if isinstance(raw, dict):
            symbol = raw.get("symbol") or raw.get("code")
            name = raw.get("sec_name") or raw.get("name") or raw.get("symbol_name")
            info = raw.get("info")
            if not name and isinstance(info, dict):
                name = info.get("sec_name") or info.get("name")
        else:
            symbol = getattr(raw, "symbol", None)
            name = getattr(raw, "sec_name", None) or getattr(raw, "name", None)
        symbol = str(symbol or "").strip().upper()
        name = clean_name(name)
        if symbol and name:
            names[symbol] = name
    return names


def names_from_meta(payload):
    """从 meta.security_names 解析名称表；结构不认识时返回空 dict。"""
    if not isinstance(payload, dict):
        return {}
    raw = payload.get("names")
    if not isinstance(raw, dict):
        # 兼容早期直接把 {symbol: name} 当值存储的写法
        raw = payload
    names = {}
    for symbol, name in raw.items():
        symbol = str(symbol or "").strip().upper()
        if symbol.lower() in _META_FIELDS:
            continue
        name = clean_name(name)
        if symbol and name:
            names[symbol] = name
    return names


def merge_names(base, updates):
    """合并名称缓存：新值覆盖旧值，空名称不覆盖已有名称。"""
    merged = dict(base or {})
    for symbol, name in (updates or {}).items():
        symbol = str(symbol or "").strip().upper()
        name = clean_name(name)
        if symbol and name:
            merged[symbol] = name
    return merged


def build_meta(symbols, cached, updates, date, updated_at):
    """生成 meta.security_names 的完整值；missing 只统计本次目标标的。"""
    merged = merge_names(cached, updates)
    missing = [str(s).upper() for s in (symbols or []) if str(s).upper() not in merged]
    return {
        "names": merged,
        "date": str(date or ""),
        "updated_at": str(updated_at or ""),
        "missing": len(missing),
    }


def display_name(symbol, name):
    """页面展示名：有名称用名称，没有则“代码（未同步）”，不返回空白。"""
    name = clean_name(name)
    if name:
        return name
    symbol = str(symbol or "").strip()
    return (symbol + UNSYNCED_SUFFIX) if symbol else "—"
