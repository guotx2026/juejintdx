# -*- coding: utf-8 -*-
"""通达信 .blk 板块文件读取与动态变化检测。"""

import hashlib
import os
import time

import config


def code_to_symbol(code):
    """将通达信板块文件中的股票代码转换为掘金 symbol。

    常见通达信板块文件规则：
        - 7 位数字：首位 0 表示深圳，1 表示上海，后 6 位为代码。
        - 6 位数字：按 A 股常见代码段推断市场。

    返回示例：SZSE.000001、SHSE.600000。
    """
    code = (code or "").strip()
    if not code:
        return None

    # 去除可能的前导/尾随空格及不可见字符。
    code = code.replace(" ", "").replace("\ufeff", "")

    if len(code) == 7:
        market_flag = code[0]
        stock_code = code[1:]
        if market_flag == "0":
            return "SZSE.{}".format(stock_code)
        if market_flag == "1":
            return "SHSE.{}".format(stock_code)
        return None

    if len(code) == 6:
        if code[0] in ("5", "6", "9"):
            return "SHSE.{}".format(code)
        return "SZSE.{}".format(code)

    return None


def parse_block_file(path):
    """读取并解析 .blk 文件，返回去重后的掘金 symbol 列表。"""
    symbols = []
    with open(path, "r", encoding="ascii", errors="ignore") as f:
        for raw_line in f:
            symbol = code_to_symbol(raw_line)
            if symbol and symbol not in symbols:
                symbols.append(symbol)
    # print(f'{path},{symbols}')            
    return symbols


def file_fingerprint(path):
    """生成文件指纹，用于判断 .blk 是否发生变化。"""
    stat = os.stat(path)
    sha = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            sha.update(chunk)
    return {
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "hash": sha.hexdigest(),
    }


def block_name_from_path(path):
    """根据文件路径返回板块名，统一大写且去掉扩展名。"""
    return os.path.splitext(os.path.basename(path))[0].strip().upper()


class BlockInfo(object):
    """一个板块快照。"""

    def __init__(self, name, path, symbols, fingerprint):
        self.name = name
        self.path = path
        self.symbols = list(symbols)
        self.fingerprint = fingerprint

    def __repr__(self):
        return "BlockInfo({}, {} stocks)".format(self.name, len(self.symbols))


def scan_blocks(block_dir=None):
    """扫描目录下所有 .blk 文件。

    返回 dict，key 为板块名，value 为 BlockInfo。
    单个文件解析失败时跳过该文件并记录原因，避免整个策略崩溃。
    """
    block_dir = block_dir or config.BLOCK_DIR
    if not os.path.isdir(block_dir):
        return {}

    result = {}
    try:
        files = [
            os.path.join(block_dir, name)
            for name in os.listdir(block_dir)
            if name.lower().endswith(".blk")
        ]
    except OSError:
        return {}

    for path in files:
        try:
            name = block_name_from_path(path)
            symbols = parse_block_file(path)
            fingerprint = file_fingerprint(path)
            result[name] = BlockInfo(name, path, symbols, fingerprint)
        except Exception as exc:  # noqa: BLE001 - 防止单文件损坏中断扫描
            print("[block_reader] 读取板块文件失败: {} -> {}".format(path, exc))
    return result


def diff_blocks(old_blocks, new_blocks):
    """比较两次扫描结果，返回新增、删除、变化的板块名。"""
    old_names = set(old_blocks.keys())
    new_names = set(new_blocks.keys())

    added = sorted(new_names - old_names)
    removed = sorted(old_names - new_names)

    changed = []
    for name in sorted(old_names & new_names):
        old = old_blocks[name]
        new = new_blocks[name]
        if old.fingerprint != new.fingerprint:
            changed.append(name)

    # 删除和变化都意味着需要重建标的池；新增也会重建。
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "affected": sorted(set(added) | set(removed) | set(changed)),
    }


def sleep_seconds(seconds):
    """避免直接依赖 SDK；仅用于本地测试脚本。"""
    time.sleep(seconds)
