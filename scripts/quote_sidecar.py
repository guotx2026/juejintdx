#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金字塔侧车发布器：在金字塔的内嵌 Python 里取行情 → 写快照文件。

**这是唯一需要贴到金字塔侧的文件**（建议放 ``D:\\juejintdx\\scripts\\``，由金字塔的
Python 策略/脚本入口执行，或直接用 ``Python\\python.exe`` 跑）。
它不做交易、不读持仓、不写 ``trader_state.db``，只把行情写进 ``run/quote_snapshot.json``。

    :: 自检（不需要金字塔行情接口）：先验证写盘/读回链路
    python scripts\\quote_sidecar.py --self-test

    :: 真实运行（API 确认后）：每 5 秒发布一次
    python scripts\\quote_sidecar.py --interval 5

为什么现在还不能直接取数
------------------------
第一阶段探测只证明了「金字塔带 CPython 3.7 + 完整 site-packages + Document\\Python 里有
201 个策略文件」，**没有**证明可调用的函数名/返回值字段。按约定不猜 API，所以
:func:`fetch_quotes` 保留为唯一待填函数：拿到 ``probe_pyramid_api.py`` 的结果后，在这里填
3~8 行即可，其余管道不用改。

运行约定
--------
* 只写 ``<repo>\\run\\`` 与 ``<repo>\\logs\\``，不写金字塔安装目录；
* 每次发布 = 一次原子替换（先写 ``.tmp`` 再 ``os.replace``），读端不会拿到半截文件；
* 异常只记日志并跳过本轮，不退出循环、不影响宿主策略；
* ``--once`` 适合先用金字塔的「运行一次」验证，``--interval`` 适合长驻。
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
INDEX_CODES = ("000016", "000300", "000688", "000905", "399006", "399330")
MEMBERS_FILE = os.path.join("config", "breadth_constituents.json")
LOG_MAX_BYTES = 2 * 1024 * 1024


# ---------------------------------------------------------------------------
# 待确认：唯一需要按实际 API 填写的地方
# ---------------------------------------------------------------------------


def fetch_quotes(codes):
    """取一次行情快照，返回 ``[{"code": "600000", "market": "sh", "last": 10.1,
    "prev_close": 10.0, "pct": 1.0}, ...]``。

    ``codes`` 是 6 位代码列表（6 个指数 + 成分股，去重后可能有几千只）。
    返回里至少要有 ``code`` 与 ``last``/``pct`` 之一，字段名会由
    ``quote_bridge.normalize`` 再做一次宽松归一。

    现在**故意留空**：在确认金字塔 Python API 之前，任何实现都是猜测。
    需要确认的三件事（拿到 ``docs/integration/pyramid-realtime.md`` §3 的结果就能填）：

    1. 模块名与导入方式（``import xxx`` 还是金字塔注入的内建模块）；
    2. 批量取快照的函数名与参数（一次能给多少只标的）；
    3. 返回对象的字段名（最新价 / 昨收 / 涨跌幅）。

    填好后删掉下面这行 ``raise``，直接返回列表即可。
    """
    raise RuntimeError(
        "fetch_quotes 尚未接入：先用 probe_pyramid_api.py 确认金字塔 Python API，"
        "再在这里填 3~8 行（细节见 docs/integration/pyramid-realtime.md §3）"
    )


# ---------------------------------------------------------------------------
# 管道
# ---------------------------------------------------------------------------


def _load_bridge(repo):
    path = os.path.join(repo, "scripts", "quote_bridge.py")
    if not os.path.isfile(path):
        raise RuntimeError("找不到发布器 pipe：%s" % path)
    spec = importlib.util.spec_from_file_location("juejintdx_quote_bridge", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_members(repo):
    """成分股名单：优先 ``config/breadth_constituents.json``；没有就只发 6 个指数。"""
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


def collect_codes(members):
    codes = list(INDEX_CODES)
    seen = set(codes)
    for item in members:
        code = str(item.get("member_code") or "")
        if len(code) == 7 and code[0] in "012":
            code = code[1:]
        if len(code) == 6 and code.isdigit() and code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


class Logger(object):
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
        print(line)
        try:
            if os.path.isfile(self.path) and os.path.getsize(self.path) > LOG_MAX_BYTES:
                os.replace(self.path, self.path + ".1")
        except OSError:
            pass
        try:
            with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
        except OSError:
            pass


def publish_once(repo, bridge, log, sqlite=False, dry_run=False):
    members, members_path = _load_members(repo)
    codes = collect_codes(members)
    if dry_run:
        log.write("[dry-run] 将请求 %d 只标的（6 指数 + %d 成分股），名单：%s" % (len(codes), len(codes) - 6, members_path))
        return 0
    raw = fetch_quotes(codes)
    snapshot, report = bridge.normalize({"source": "pyramid:python", "quotes": raw}, seq=_next_seq(repo, bridge),
                                        members_extra=members)
    if not snapshot["quotes"]:
        log.write("[跳过] 本轮没有可用行情")
        return 1
    out_dir = os.path.join(repo, "run")
    json_path = bridge.write_json(snapshot, out_dir)
    if sqlite:
        bridge.write_sqlite(snapshot, out_dir)
    log.write("[发布] %d 条行情 / %d 条成分映射 / seq=%d → %s"
              % (report["quotes"], report["members"], report["seq"], json_path))
    return 0


def _next_seq(repo, bridge):
    path = os.path.join(repo, "run", "quote_snapshot.json")
    return bridge._next_seq(path) if hasattr(bridge, "_next_seq") else 1


def self_test(repo, bridge, log):
    """不需要金字塔：造一份快照，再用消费端读回，验证链路。"""
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    quotes = [
        {"code": "000300", "market": "sh", "name": "沪深300", "last": 3980.12, "prev_close": 3950.0, "pct": 0.76, "ts": stamp},
        {"code": "600000", "market": "sh", "name": "浦发银行", "last": 10.0, "prev_close": 10.2, "pct": -1.96, "ts": stamp},
    ]
    snapshot, report = bridge.normalize(
        {"source": "sidecar:selftest", "quote_ts": stamp, "quotes": quotes},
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
    log.write("[自检] 读回 state=%s age=%s quotes=%s indices=%s reason=%s"
              % (loaded["state"], loaded["age_seconds"], loaded["stats"]["quotes"],
                 loaded["stats"]["indices"], loaded["reason"] or "-"))
    return 0 if loaded["state"] == "fresh" and loaded["stats"]["quotes"] >= 2 else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="金字塔侧车发布器（只写 run/ 快照，不碰交易）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help="juejintdx 部署目录")
    parser.add_argument("--interval", type=float, default=5.0, help="发布间隔（秒），0 表示只跑一次")
    parser.add_argument("--once", action="store_true", help="只发布一次就退出")
    parser.add_argument("--sqlite", action="store_true", help="同时写 run/quote.sqlite")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要请求的标的，不取数")
    parser.add_argument("--self-test", action="store_true", help="不取数，自检写盘/读回")
    args = parser.parse_args(argv)

    log = Logger(os.path.join(args.repo, "logs", "quote_sidecar.log"))
    try:
        bridge = _load_bridge(args.repo)
    except Exception as exc:  # 宿主进程里不能因为管道缺失而崩
        log.write("[致命] 加载发布器失败：%s" % exc)
        return 2

    if args.self_test:
        return self_test(args.repo, bridge, log)

    if args.once or args.interval <= 0:
        try:
            return publish_once(args.repo, bridge, log, sqlite=args.sqlite, dry_run=args.dry_run)
        except Exception as exc:
            log.write("[失败] %s" % exc)
            log.write(traceback.format_exc())
            return 1

    log.write("[启动] 间隔 %.1f 秒，repo=%s" % (args.interval, args.repo))
    while True:
        try:
            publish_once(args.repo, bridge, log, sqlite=args.sqlite, dry_run=args.dry_run)
        except KeyboardInterrupt:
            log.write("[退出] 手动中断")
            return 0
        except Exception as exc:
            # 行情接口抖一下就跳过本轮，绝不把异常抛回宿主
            log.write("[失败] %s" % exc)
        time.sleep(max(1.0, args.interval))


if __name__ == "__main__":
    sys.exit(main())
