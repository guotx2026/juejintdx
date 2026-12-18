# -*- coding: utf-8 -*-
"""通达信板块文件（blocknew 目录）读取。

通达信 `T0002/blocknew` 下每个 `.blk` 是一个板块成分文件，每行一个标的，格式为
"市场前缀 + 6 位代码"，实测样例（CXGN.blk / SSXG.blk）：

    0002409   -> 深市 002409
    1688019   -> 沪市 688019
    0301370   -> 深市 301370

约定：
    * 首字符 0 = 深市（SZSE），1 = 沪市（SHSE）
    * 兼容只写 6 位代码（按首位推断：6 -> 沪，0/3 -> 深）
    * 空行、以 # 开头的注释行、指数等非股票代码（如 1A0001）会被跳过
    * 文件是纯 ASCII，含 CRLF 与可能的 BOM，本模块统一按文本读取并清洗
"""

import io
import os
import re

MARKET_BY_PREFIX = {"1": "SHSE", "0": "SZSE"}
# 通达信里 2 开头多为北交所/其他市场，gm 文档支持列表中没有 BJSE，直接跳过
UNSUPPORTED_PREFIX = {"2"}

_CODE7 = re.compile(r"^(\d)(\d{6})$")


def parse_tdx_code(raw):
    """单行文本 -> symbol；无法识别返回 None。"""
    text = str(raw or "").strip().lstrip("\ufeff").upper()
    if not text or text.startswith("#"):
        return None
    text = text.split()[0].strip('",;')
    match = _CODE7.match(text)
    if match:
        prefix, code = match.group(1), match.group(2)
        if prefix in UNSUPPORTED_PREFIX:
            return None
        market = MARKET_BY_PREFIX.get(prefix)
        return "%s.%s" % (market, code) if market else None
    if len(text) == 6 and text.isdigit():
        head = text[0]
        if head == "6":
            return "SHSE.%s" % text
        if head in ("0", "3"):
            return "SZSE.%s" % text
        return None
    return None


def read_blk_file(path):
    """读取板块文件，返回 (symbols, skipped_lines)。

    symbols 按文件顺序去重；skipped_lines 是识别不出代码的非空行数（用于告警）。
    """
    symbols, seen, skipped = [], set(), 0
    with open(path, "r", encoding="utf-8-sig", errors="ignore") as fp:
        for line in fp:
            symbol = parse_tdx_code(line)
            if not symbol:
                if line.strip():
                    skipped += 1
                continue
            if symbol not in seen:
                seen.add(symbol)
                symbols.append(symbol)
    return symbols, skipped


def symbol_to_tdx_code(symbol):
    """symbol -> 通达信 7 位代码：SHSE.600000 -> 1600000；SZSE.000001 -> 0000001。"""
    text = str(symbol or "").strip().upper()
    if "." not in text:
        return None
    market, code = text.split(".", 1)
    if len(code) != 6 or not code.isdigit():
        return None
    if market == "SHSE":
        return "1" + code
    if market == "SZSE":
        return "0" + code
    return None


def append_symbols(path, symbols):
    """把 symbol 追加到 .blk 末尾，返回 (新增数量, 跳过数量)。

    已存在的代码、无法转换的代码（如北交所）计入"跳过"，不会重复写入；
    写回统一用 CRLF，原有行顺序与内容保持不变。
    """
    existing, _ = read_blk_file(path)
    existing_set = set(existing)
    lines = []
    added = 0
    skipped = 0
    for symbol in symbols or []:
        sym = str(symbol or "").strip().upper()
        if not sym:
            continue
        if sym in existing_set:
            skipped += 1
            continue
        code = symbol_to_tdx_code(sym)
        if not code:
            skipped += 1
            continue
        existing_set.add(sym)
        lines.append(code)
        added += 1

    if lines:
        # newline="" 保留原始行尾，避免把已有 CRLF 读成 LF 后再写回去
        raw = io.open(path, "r", encoding="utf-8-sig", errors="ignore",
                      newline="").read()
        if raw and not raw.endswith("\n"):
            raw += "\r\n"
        payload = raw + "\r\n".join(lines) + "\r\n"
        with io.open(path, "w", encoding="ascii", errors="ignore", newline="") as fp:
            fp.write(payload)
    return added, skipped


def remove_symbols(path, symbols):
    """从 .blk 删除指定 symbol，返回删除的行数；其余行原样保留。

    匹配规则与 :func:`read_blk_file` 一致（7 位前缀码或 6 位代码），
    因此传 ``SHSE.600000`` 能删掉文件里的 ``1600000`` 或 ``600000``。
    """
    targets = {
        str(symbol or "").strip().upper()
        for symbol in (symbols or [])
        if str(symbol or "").strip()
    }
    if not targets:
        return 0
    with io.open(path, "r", encoding="utf-8-sig", errors="ignore", newline="") as fp:
        lines = fp.readlines()
    kept, removed = [], 0
    for line in lines:
        symbol = parse_tdx_code(line)
        if symbol and symbol in targets:
            removed += 1
            continue
        kept.append(line)
    if removed:
        with io.open(path, "w", encoding="ascii", errors="ignore", newline="") as fp:
            fp.write("".join(kept))
    return removed


def list_blk_files(tdx_dir):
    """列出目录下的 .blk 文件名（含扩展名，忽略 .bak 等备份），按名称排序。"""
    if not tdx_dir or not os.path.isdir(tdx_dir):
        return []
    names = []
    for name in os.listdir(tdx_dir):
        if not name.lower().endswith(".blk"):
            continue
        names.append(name)
    return sorted(names)


def resolve_blk_path(tdx_dir, blk_file):
    """定位板块文件：可带可不带 .blk 后缀；不存在返回 None。"""
    if not tdx_dir or not os.path.isdir(tdx_dir) or not blk_file:
        return None
    name = str(blk_file).strip()
    if not name:
        return None
    if not name.lower().endswith(".blk"):
        name += ".blk"
    path = os.path.join(tdx_dir, name)
    return path if os.path.isfile(path) else None
