#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金字塔侧车发布器：以「金字塔 Python 策略」形态取行情 → 写快照文件。

实现依据是用户已在金字塔里跑通的参考实现 ``ETFStatus_jzt.py``（见
``docs/integration/pyramid-realtime.md`` §2）。它证明可用的接口只有下面这几个：

* ``from PythonApi import *`` —— 金字塔注入的模块名就是 **PythonApi**；
* ``get_dynainf(code, 14)`` —— 动态行情，字段 14 = **涨跌幅（小数，0.01 表示 1%）**；
  code 用金字塔格式 ``SH510300`` / ``SZ159915``；
* ``get_blocks(板块名, 1)`` —— 取板块成分股列表，元素同样是 ``SH600000`` 这种格式；
* ``update_blocks(codes, 板块名)`` —— 建/改板块（参考实现用它建 ETF 板块，本侧车**不用**，
  避免改动金字塔的板块配置）；
* ``log_debug_info(路径, 文本)`` —— 金字塔日志。

生命周期也照参考实现对齐：

* ``init(context)`` —— 启动时解析目录、准备日志、检查接口是否可见；
* ``handle_bar(context)`` —— 金字塔按策略周期反复调用，**本模块自己按 ``REFRESH_SEC`` 节流**；
* ``exit(context)`` —— 停止时落一条日志。

因此运行方式是：**把这个 .py 当策略脚本放进金字塔并启动**（或先用
``Python\\python.exe`` 以 ``--once`` 跑一次验证），不需要额外的守护进程、不开端口。

取不到的字段（最新价 / 昨收 / 成交量 / 成交额）一律留 ``None`` 并写进快照 ``warnings``，
不用假值填充；涨跌幅单位若与参考实现不符（超过 A 股单日涨跌幅上限）整条丢弃并告警。

    :: 不进金字塔也能自检
    python scripts\\quote_sidecar.py --repo D:\\juejintdx --self-test

    :: 进金字塔后：先在命令行验一次（需要 PythonApi 可用时才拿得到行情）
    python scripts\\quote_sidecar.py --repo D:\\juejintdx --once

边界：只写 ``<repo>\\run\\`` 与 ``<repo>\\logs\\``，不写金字塔安装目录、不改板块、不碰
``trader_state.db``、不参与任何交易判断；异常只记日志，不向宿主抛。
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import sys
import time
import traceback

DEFAULT_REPO = r"D:\juejintdx"
MEMBERS_FILE = os.path.join("config", "breadth_constituents.json")
LOG_MAX_BYTES = 2 * 1024 * 1024

#: 涨跌幅换算：参考实现注释明确「API 返回小数（0.01=1%）」，所以 ×100。
#: 若真机上发现 field 14 直接是百分数，把它改成 1.0 即可（见 docs §2.4）。
PCT_SCALE = 100.0
#: 换算后的绝对值上限：新股首日 +44%、北交所 ±30% 都属正常，50 以上只可能是 ×100 用错了。
PCT_LIMIT = 60.0

#: 6 个受监控指数 → 金字塔代码（市场前缀 + 6 位）
INDEX_CODES = (
    ("000016", "sh"),
    ("000300", "sh"),
    ("000688", "sh"),
    ("000905", "sh"),
    ("399006", "sz"),
    ("399330", "sz"),
)

#: 指数取不到行情时的代理 ETF（参考实现里这 9 只都能正常取到涨跌幅）
INDEX_PROXY_ETFS = {
    "000016": (("510050", "sh"),),
    "000300": (("510300", "sh"), ("159919", "sz")),
    "000688": (("588000", "sh"), ("588080", "sh")),
    "000905": (("510500", "sh"), ("159922", "sz")),
    "399006": (("159915", "sz"),),
    "399330": (("159901", "sz"),),
}

#: 指数 → 金字塔板块名候选。**第一个名字必须与参考实现完全一致**（那才是金字塔里真实存在的），
#: 其余只是深浅市命名差异的兜底；全部落空会连同「试过哪些名字、各返回了什么」一起写进 warnings。
INDEX_BLOCKS = {
    "000016": ("上证50", "上证50指数", "上证50ETF"),
    "000300": ("沪深300", "沪深300指数", "沪深300ETF"),
    "000688": ("科创50", "科创板50", "科创50指数"),
    "000905": ("中证500", "中证500指数", "中证500ETF"),
    "399006": ("创业板指", "创业板指数", "创业板", "创业板ETF"),
    "399330": ("深证100", "深证100指数", "深证100R", "深证100ETF"),
}

#: 采样间隔（秒）：参考实现用 60 秒节流，实时场景收紧到 5 秒；实际粒度仍受金字塔
#: 调用 handle_bar 的周期限制（1 分钟图 → 最快 1 分钟一次）。
REFRESH_SEC = 5

#: 金字塔注入的 API；不在金字塔里跑时保持空字典，所有取数函数会明确报「不可用」
_API = {}
PYRAMID_API = False
try:  # pragma: no cover - 只有金字塔里才有这个模块
    from PythonApi import get_blocks, get_dynainf

    _API = {"get_dynainf": get_dynainf, "get_blocks": get_blocks}
    PYRAMID_API = True
except Exception:  # ImportError 之外，金字塔启动早期也可能拿到半初始化的模块
    _API = {}
    PYRAMID_API = False


# ---------------------------------------------------------------------------
# 代码格式与单位
# ---------------------------------------------------------------------------


def pyramid_code(code6, market=None):
    """``("510300", "sh")`` → ``"SH510300"``（参考实现里的写法）。"""
    text = str(code6 or "").strip().upper()
    if len(text) == 8 and text[:2] in ("SH", "SZ", "BJ"):
        return text
    if len(text) == 7 and text[0] in "012" and text[1:].isdigit():
        prefix = {"1": "SH", "0": "SZ", "2": "BJ"}.get(text[0], "SH")
        return prefix + text[1:]
    market = str(market or "").lower()
    prefix = {"sh": "SH", "sz": "SZ", "bj": "BJ"}.get(market)
    if prefix is None:
        prefix = "SH" if text[:1] == "6" else "SZ"
    return prefix + text


def split_code(raw):
    """金字塔代码 → ``(6 位代码, market)``；无法识别返回 ``("", "")``。"""
    text = str(raw or "").strip().upper()
    if len(text) == 8 and text[:2] in ("SH", "SZ", "BJ"):
        return text[2:], text[:2].lower()
    if len(text) == 7 and text[0] in "012" and text[1:].isdigit():
        return text[1:], {"1": "sh", "0": "sz", "2": "bj"}[text[0]]
    if len(text) == 6 and text.isdigit():
        return text, "sh" if text[0] == "6" else "sz"
    return "", ""


def _pct_value(raw):
    """field 14 → 百分数；返回 ``(pct, reason)``，reason 非空表示这条不可用。"""
    if raw is None:
        return None, "空值"
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None, "非数值"
    if number != number:  # NaN
        return None, "NaN"
    pct = number * PCT_SCALE
    if abs(pct) > PCT_LIMIT:
        return None, "单位可疑(%.4f→%+.2f%%)" % (number, pct)
    return round(pct, 4), ""


# ---------------------------------------------------------------------------
# 取数（参考实现的两个函数）
# ---------------------------------------------------------------------------


def _require(name):
    func = _API.get(name)
    if func is None:
        raise RuntimeError(
            "金字塔接口 %s 不可用：本脚本需要在金字塔里以 Python 策略方式运行（或金字塔的 "
            "python.exe 能 import PythonApi）" % name
        )
    return func


def fetch_quotes(pairs):
    """取一次涨跌快照。

    ``pairs``：``[(6 位代码, market), ...]``。
    返回 ``(quotes, warnings, detail)``；``detail`` 记录 ``requested/quoted`` 与
    「无报价」「单位可疑」的代码清单，供发布端区分「没行情」和「解析失败」。
    取不到的条目直接不出现（不填假值），由消费端计为 ``no_quote``。
    """
    get_dynainf = _require("get_dynainf")
    quotes = []
    warnings = []
    detail = {"requested": 0, "quoted": 0, "no_quote": [], "unit_dropped": []}

    for code6, market in pairs:
        detail["requested"] += 1
        pct, reason = _pct_value(_safe_dynainf(get_dynainf, pyramid_code(code6, market)))
        if pct is None:
            if reason.startswith("单位可疑"):
                detail["unit_dropped"].append(code6)
            else:
                detail["no_quote"].append(code6)
            continue
        detail["quoted"] += 1
        quotes.append(
            {
                "code": code6,
                "market": market,
                "name": "",
                "last": None,       # field 14 只有涨跌幅，最新价留空
                "prev_close": None,  # 昨收同样取不到
                "pct": pct,
                "volume": None,
                "amount": None,
                "ts": "",
            }
        )

    if detail["no_quote"]:
        warnings.append(
            "%d 只标的 get_dynainf(code, 14) 返回空/异常（多为停牌或未订阅），计为无行情、"
            "不计入涨跌家数；示例：%s" % (len(detail["no_quote"]), "、".join(detail["no_quote"][:5]))
        )
    if detail["unit_dropped"]:
        warnings.append(
            "%d 只标的涨跌幅换算后超出 ±%d%%，疑似单位不符（field 14 可能已是百分数）；"
            "确认后可把 PCT_SCALE 改为 1.0；示例：%s"
            % (len(detail["unit_dropped"]), int(PCT_LIMIT), "、".join(detail["unit_dropped"][:5]))
        )
    warnings.append("最新价/昨收/成交量/成交额未取：参考实现只用 field 14（涨跌幅），这些字段号未确认")
    return quotes, warnings, detail


def _safe_dynainf(get_dynainf, code):
    try:
        return get_dynainf(code, 14)
    except Exception:
        return None


def fetch_indices(warnings):
    """6 个指数：先用指数代码取，取不到再用参考实现验证过的 ETF 代理。"""
    get_dynainf = _require("get_dynainf")
    quotes = []
    for code6, market in INDEX_CODES:
        pct, _reason = _pct_value(_safe_dynainf(get_dynainf, pyramid_code(code6, market)))
        entry = {
            "code": code6,
            "market": market,
            "name": "",
            "last": None,
            "prev_close": None,
            "pct": pct,
            "volume": None,
            "amount": None,
            "ts": "",
        }
        if pct is None:
            for etf6, etf_market in INDEX_PROXY_ETFS.get(code6, ()):
                etf_pct, _etf_reason = _pct_value(_safe_dynainf(get_dynainf, pyramid_code(etf6, etf_market)))
                if etf_pct is not None:
                    entry["pct"] = etf_pct
                    entry["proxy"] = "etf:" + etf6
                    warnings.append("指数 %s 取不到行情，改用 ETF %s 代理（涨跌幅同源）" % (code6, etf6))
                    break
            else:
                warnings.append("指数 %s 与其代理 ETF 都取不到涨跌幅，本轮不计入" % code6)
                continue
        quotes.append(entry)
    return quotes


def _describe_return(value):
    """把 get_blocks 的返回值说清楚，供「取不到」的告警定位。"""
    if value is None:
        return "返回 None"
    try:
        length = len(value)
    except TypeError:
        return "返回 %s" % type(value).__name__
    if length == 0:
        return "返回空列表"
    return "返回 %d 只" % length


def fetch_members(warnings):
    """用 ``get_blocks(板块名, 1)`` 取 6 个指数的成分股（板块名以参考实现为准）。

    返回 ``{"members": [...], "details": {指数: {...}}, "unparsed": [...]}``：

    * ``details[code]["block"]`` 命中的板块名，``count`` 归一后的只数，
      ``attempts`` 里是「试过哪个名字 → 返回了什么」，全部落空时也会原样带进告警；
    * ``unparsed`` 是 ``split_code`` 认不出的原始代码（属代码格式问题，必须显式报出来）。
    """
    get_blocks = _require("get_blocks")
    members = []
    details = {}
    unparsed = []

    for index_code, names in sorted(INDEX_BLOCKS.items()):
        attempts = []
        found = None
        used = ""
        for name in names:
            try:
                got = get_blocks(name, 1)
                attempts.append((name, _describe_return(got)))
            except Exception as exc:
                attempts.append((name, "异常：%s" % exc))
                got = None
            if got:
                found = got
                used = name
                break
        if not found:
            details[index_code] = {
                "block": "",
                "count": 0,
                "attempts": attempts,
            }
            warnings.append(
                "板块 %s 取不到成分：%s"
                % (index_code, "；".join("%s → %s" % (name, text) for name, text in attempts))
            )
            continue

        seen = set()
        for raw in found:
            code6, market = split_code(raw)
            if not code6:
                if len(unparsed) < 10:
                    unparsed.append(str(raw))
                continue
            if code6 in seen:
                continue
            seen.add(code6)
            members.append({"index_code": index_code, "member_code": code6, "market": market})
        details[index_code] = {"block": used, "count": len(seen), "attempts": attempts}

    if unparsed:
        warnings.append(
            "有成分代码无法归一（应为 SH600000 / SZ000001 / 600000 形式）：%s" % "、".join(unparsed)
        )
    return {"members": members, "details": details, "unparsed": unparsed}


# ---------------------------------------------------------------------------
# 管道：归一 + 原子写盘
# ---------------------------------------------------------------------------


def _load_bridge(repo):
    path = os.path.join(repo, "scripts", "quote_bridge.py")
    if not os.path.isfile(path):
        raise RuntimeError("找不到发布器管道：%s" % path)
    spec = importlib.util.spec_from_file_location("juejintdx_quote_bridge", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_members_file(repo):
    """本地成分名单兜底：``{"000300": ["1600000", ...]}``。"""
    path = os.path.join(repo, MEMBERS_FILE)
    if not os.path.isfile(path):
        return [], path
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return [], path
    members = []
    if isinstance(data, dict):
        for index_code, codes in data.items():
            if isinstance(codes, list):
                for code in codes:
                    members.append({"index_code": str(index_code), "member_code": code})
    return members, path


def collect_pairs(members):
    """成分股 → 去重后的 ``[(6 位代码, market)]``；指数单独由 ``fetch_indices`` 取，避免重复调用。"""
    pairs = []
    seen = set()
    for item in members:
        code6, market = split_code(item.get("member_code"))
        if not code6 or code6 in seen:
            continue
        seen.add(code6)
        pairs.append((code6, market or "sh"))
    return pairs


def _next_seq(repo, bridge):
    path = os.path.join(repo, "run", "quote_snapshot.json")
    return bridge._next_seq(path) if hasattr(bridge, "_next_seq") else 1


def publish_once(repo, bridge, log, sqlite=True):
    """取一次 → 归一 → 原子写；返回发布条数（0 表示本轮没有可用行情）。"""
    if not PYRAMID_API:
        raise RuntimeError("当前进程里没有 PythonApi：请在金字塔里以 Python 策略方式运行本脚本")

    warnings = []
    info = fetch_members(warnings)
    block_members = info["members"]
    local_members, local_path = _load_members_file(repo)
    if not block_members and local_members:
        warnings.append("金字塔板块全部取不到成分，改用本地名单：%s" % local_path)
    members = block_members or local_members
    details = info["details"] if block_members else {}

    index_list = fetch_indices(warnings)
    pairs = collect_pairs(members)
    fetched, quote_warnings, detail = fetch_quotes(pairs)
    warnings.extend(quote_warnings)

    member_codes = set(code for code, _market in pairs)
    no_quote = [code for code in detail["no_quote"] if code in member_codes]
    unit_dropped = [code for code in detail["unit_dropped"] if code in member_codes]
    stats = {
        "quotes": len(index_list) + len(fetched),
        "index_quotes": len(index_list),
        "members": len(members),
        "unique_members": len(member_codes),
        "member_quotes": len(member_codes) - len(no_quote) - len(unit_dropped),
        "no_quote_members": len(no_quote),
        "unit_dropped_members": len(unit_dropped),
        "unparsed_members": len(info["unparsed"]),
    }

    snapshot, report = bridge.normalize(
        {
            "source": "pyramid:pythonapi",
            "quote_ts": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "quotes": list(index_list) + fetched,
            "members": members,
            "warnings": warnings,
            "stats": stats,
        },
        seq=_next_seq(repo, bridge),
        members_extra=[],
    )
    if not snapshot["quotes"]:
        log.write("[跳过] 本轮没有可用行情（接口返回空）")
        return 0
    out_dir = os.path.join(repo, "run")
    json_path = bridge.write_json(snapshot, out_dir)
    if sqlite:
        bridge.write_sqlite(snapshot, out_dir)
    log.write(
        "[发布] 行情 %d（指数 %d / 成分 %d）/ 成分映射 %d（唯一 %d）/ 无行情 %d / "
        "单位异常 %d / 未识别代码 %d / seq=%d → %s"
        % (stats["quotes"], stats["index_quotes"], stats["member_quotes"], stats["members"],
           stats["unique_members"], stats["no_quote_members"], stats["unit_dropped_members"],
           stats["unparsed_members"], report["seq"], json_path)
    )
    for index_code in sorted(INDEX_BLOCKS):
        item = details.get(index_code)
        if item and item["count"]:
            log.write("  · 成分 %s ← 板块「%s」%d 只" % (index_code, item["block"], item["count"]))
        else:
            attempts = "；".join("%s→%s" % (name, text) for name, text in (item or {}).get("attempts", []))
            log.write("  · 成分 %s ← 缺席（%s）" % (index_code, attempts or "未尝试"))
    for item in warnings[:12]:
        log.write("  ! " + str(item))
    return report["quotes"]


class Logger(object):
    """只写一条通道：UTF-8 文本文件 + 标准输出。

    早先的版本还会把同一行交给金字塔 ``log_debug_info(self.path, ...)``，两次写入落在同一个
    文件里：金字塔按 GBK 追加，文件本身是 UTF-8，于是每行出现两遍、第二遍还是乱码。
    现在**不再调用** ``log_debug_info``；要看金字塔自己的日志就另开目录，绝不能指向本文件。
    """

    def __init__(self, path):
        self.path = path
        try:
            directory = os.path.dirname(path)
            if directory and not os.path.isdir(directory):
                os.makedirs(directory)
        except OSError:
            pass

    def write(self, text):
        line = "%s %s" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text)
        try:
            print(line)
        except UnicodeEncodeError:  # 金字塔 GUI 控制台是 GBK
            print(line.encode("gbk", "replace").decode("gbk", "replace"))
        try:
            if os.path.isfile(self.path) and os.path.getsize(self.path) > LOG_MAX_BYTES:
                os.replace(self.path, self.path + ".1")
        except OSError:
            pass
        try:
            # 金字塔里 open() 的默认编码随 locale（cp936），必须显式指定 UTF-8
            with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
        except OSError:
            pass


def resolve_repo(path=None):
    for candidate in (path, os.environ.get("JUEJINTDX_HOME"), DEFAULT_REPO):
        text = str(candidate or "").strip().strip('"')
        if text and os.path.isdir(text):
            return os.path.abspath(text)
    return os.path.abspath(".")


# ---------------------------------------------------------------------------
# 自检（不需要金字塔）
# ---------------------------------------------------------------------------


def self_test(repo, bridge, log):
    now = dt.datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    quotes = [
        {"code": "000300", "market": "sh", "name": "沪深300", "last": None, "prev_close": None,
         "pct": -1.21, "ts": stamp},
        {"code": "600000", "market": "sh", "name": "浦发银行", "last": None, "prev_close": None,
         "pct": -1.96, "ts": stamp},
    ]
    snapshot, report = bridge.normalize(
        {"source": "sidecar:selftest", "quote_ts": stamp, "quotes": quotes,
         "warnings": ["自检快照：涨跌幅为构造值，不代表行情"]},
        seq=1,
        members_extra=[{"index_code": "000300", "member_code": "600000"}],
    )
    out_dir = os.path.join(repo, "run")
    json_path = bridge.write_json(snapshot, out_dir)
    log.write("[自检] 已写 %s（%d 条行情）" % (json_path, report["quotes"]))

    consumer_path = os.path.join(repo, "readside", "quote_source.py")
    if not os.path.isfile(consumer_path):
        log.write("[自检] 未找到 %s，跳过读回校验" % consumer_path)
        return 1
    spec = importlib.util.spec_from_file_location("juejintdx_quote_source", consumer_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    loaded = module.load(path=json_path)
    log.write(
        "[自检] 读回 state=%s age=%s quotes=%s indices=%s reason=%s"
        % (loaded["state"], loaded["age_seconds"], loaded["stats"]["quotes"],
           loaded["stats"]["indices"], loaded["reason"] or "-")
    )
    return 0 if loaded["state"] == "fresh" and loaded["stats"]["quotes"] >= 2 else 1


# ---------------------------------------------------------------------------
# 金字塔策略入口（与参考实现一致）
# ---------------------------------------------------------------------------


def init(context):
    """金字塔策略初始化：只准备目录与日志，不取数、不改板块。"""
    repo = resolve_repo(getattr(context, "quote_repo", None))
    context.quote_repo = repo
    context.quote_log = Logger(os.path.join(repo, "logs", "quote_sidecar.log"))
    context.quote_last = 0.0
    context.quote_bridge = None
    log = context.quote_log
    log.write("========== 市场温度侧车启动 ==========")
    log.write("repo   = " + repo)
    log.write("run    = " + os.path.join(repo, "run"))
    log.write("PythonApi 可见 = " + ("是" if PYRAMID_API else "否（本轮不会取数）"))
    try:
        context.quote_bridge = _load_bridge(repo)
    except Exception as exc:
        log.write("[致命] 加载发布器失败：%s" % exc)
    try:
        os.makedirs(os.path.join(repo, "run"))
    except OSError:
        pass


def handle_bar(context):
    """金字塔按策略周期回调；本函数按 REFRESH_SEC 节流，异常不外抛。"""
    repo = getattr(context, "quote_repo", None) or resolve_repo()
    log = getattr(context, "quote_log", None) or Logger(os.path.join(repo, "logs", "quote_sidecar.log"))
    bridge = getattr(context, "quote_bridge", None)
    if bridge is None:
        try:
            bridge = context.quote_bridge = _load_bridge(repo)
        except Exception as exc:
            log.write("[跳过] 发布器不可用：%s" % exc)
            return
    now_ts = time.time()
    if now_ts - float(getattr(context, "quote_last", 0.0) or 0.0) < REFRESH_SEC:
        return
    context.quote_last = now_ts
    try:
        publish_once(repo, bridge, log, sqlite=True)
    except Exception as exc:
        # 行情接口抖一下只跳过本轮，绝不把异常抛回宿主策略
        log.write("[失败] %s" % exc)


def exit(context):
    log = getattr(context, "quote_log", None)
    if log is not None:
        log.write("市场温度侧车停止")


# ---------------------------------------------------------------------------
# 独立运行（验证 / 自检）
# ---------------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="金字塔行情侧车发布器（策略形态：init/handle_bar/exit；支持独立自检）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--repo", default=None, help="juejintdx 部署目录（默认 D:\\juejintdx）")
    parser.add_argument("--interval", type=float, default=0.0, help="独立运行的循环间隔（秒），0 只跑一次")
    parser.add_argument("--once", action="store_true", help="只发布一次")
    parser.add_argument("--self-test", action="store_true", help="不取数，自检写盘/读回")
    parser.add_argument("--dry-run", action="store_true", help="只打印将请求的标的与接口可用性")
    parser.add_argument("--api-check", action="store_true", help="打印 PythonApi 里可见的函数名")
    args = parser.parse_args(argv)

    repo = resolve_repo(args.repo)
    log = Logger(os.path.join(repo, "logs", "quote_sidecar.log"))

    if args.api_check:
        names = sorted(_API)
        log.write("[检查] PythonApi 可见：%s" % ("、".join(names) if names else "无（不在金字塔进程里）"))
        return 0 if names else 1

    try:
        bridge = _load_bridge(repo)
    except Exception as exc:
        log.write("[致命] %s" % exc)
        return 2

    if args.self_test:
        return self_test(repo, bridge, log)

    if args.dry_run:
        local_members, path = _load_members_file(repo)
        pairs = collect_pairs(local_members)
        log.write("[dry-run] PythonApi=%s，将请求 %d 只（6 指数 + %d 成分/本地名单 %s）"
                  % ("可见" if PYRAMID_API else "不可见", len(pairs), max(0, len(pairs) - 6), path))
        return 0

    if args.once or args.interval <= 0:
        try:
            count = publish_once(repo, bridge, log, sqlite=True)
            return 0 if count else 1
        except Exception as exc:
            log.write("[失败] %s" % exc)
            if args.once:
                log.write(traceback.format_exc())
            return 1

    log.write("[启动] 独立循环 %.1f 秒，repo=%s" % (args.interval, repo))
    while True:
        try:
            publish_once(repo, bridge, log, sqlite=True)
        except KeyboardInterrupt:
            log.write("[退出] 手动中断")
            return 0
        except Exception as exc:
            log.write("[失败] %s" % exc)
        time.sleep(max(1.0, args.interval))


if __name__ == "__main__":
    sys.exit(main())
