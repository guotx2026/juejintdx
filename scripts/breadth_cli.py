#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""市场温度（冰点/沸点）采集与查看 CLI。

用法::

    python scripts/breadth_cli.py scan        # 采集一次并落盘（计划任务用）
    python scripts/breadth_cli.py show        # 打印当前判定结果（JSON）
    python scripts/breadth_cli.py show --text # 同上，人类可读表格
    python scripts/breadth_cli.py diagnose    # 只读诊断：路径/日线日期/成分股名单

约定：

* 只读通达信本地日线，只写 ``config/`` 下的三个文件（阈值 / 快照 / 留痕）；
* 不打开 ``trader_state.db``，不影响策略进程；
* 目录用 ``--config-dir`` / ``--tdx`` 覆盖，也支持 ``BREADTH_CONFIG_DIR``、
  ``BREADTH_TDX``、``TDX_HOME`` 环境变量；
* 退出码：0 正常；1 采集失败或无数据；2 参数不合法。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from readside import breadth  # noqa: E402

STATUS_MARK = {"ice": "冰点保持", "boil": "沸点保持", "normal": "未触发", "unknown": "缺失", "disabled": "停用"}


def _dump(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_scan(args) -> int:
    result = breadth.collect_and_store(
        tdx_root=args.tdx,
        directory=args.config_dir,
        min_gap=0 if args.force else 5,
    )
    _dump(result)
    return 0 if result.get("status") in ("ok", "throttled") else 1


def cmd_show(args) -> int:
    payload = breadth.build_payload(directory=args.config_dir)
    if args.text:
        _print_text(payload)
        return 0 if payload.get("status") == "ok" else 1
    _dump(payload)
    return 0 if payload.get("status") == "ok" else 1


def _print_text(payload: dict) -> None:
    fresh = payload.get("freshness") or {}
    print("数据日期 %s · 采集 %s · %s" % (
        payload.get("data_date") or "—",
        payload.get("collected_at") or "—",
        fresh.get("label") or "—",
    ))
    print("配置 %s（%s）· 状态 %s %s" % (
        payload.get("config", {}).get("path"),
        payload.get("config", {}).get("source"),
        payload.get("status"),
        payload.get("message") or "",
    ))
    print("")
    print("%-10s %-8s %8s %6s %6s %6s %6s  %s" % ("指数", "状态", "指数%", "上涨", "平盘", "下跌", "停牌", "说明"))
    for row in payload.get("indices") or []:
        counts = row.get("counts") or {}
        pct = row.get("index_pct")
        print("%-10s %-8s %8s %6s %6s %6s %6s  %s" % (
            row.get("name") or row.get("code"),
            STATUS_MARK.get(row.get("status"), row.get("status")),
            "—" if pct is None else "%+.2f" % pct,
            counts.get("up", "—"),
            counts.get("flat", "—"),
            counts.get("down", "—"),
            counts.get("suspended", "—"),
            row.get("status_note") or "",
        ))
    summary = payload.get("summary") or {}
    print("")
    print("汇总：冰点 %s / 沸点 %s / 正常 %s / 缺失 %s · 成分股 %s 只（有效 %s）" % (
        summary.get("ice", 0), summary.get("boil", 0), summary.get("normal", 0),
        summary.get("unknown", 0), summary.get("members", 0), summary.get("traded", 0),
    ))
    warnings = payload.get("warnings") or []
    if warnings:
        print("")
        print("提示：")
        for item in warnings:
            print("  - " + item)


def cmd_diagnose(args) -> int:
    root = breadth.resolve_tdx_root(args.tdx)
    report = {
        "tdx_root": root,
        "vipdoc": os.path.isdir(os.path.join(root, "vipdoc")),
        "config_dir": str(breadth.config_dir(args.config_dir)),
        "config": {},
        "files": [],
        "blocks": [],
        "calendar": {},
    }
    loaded = breadth.load_config(args.config_dir)
    report["config"] = {"source": loaded["meta"]["source"], "path": loaded["meta"]["path"], "error": loaded["meta"]["error"]}
    cache_dir = os.path.join(root, "T0002", "hq_cache")
    block_path = os.path.join(cache_dir, "block_zs.dat")
    blocks = breadth._parse_block_dat(block_path) if os.path.isfile(block_path) else {}
    report["blocks"] = sorted(
        ({"name": name, "members": len(codes)} for name, codes in blocks.items()),
        key=lambda item: item["name"],
    )
    for defn in breadth.INDEX_DEFS:
        rows = breadth.read_day_tail(breadth.day_path(root, defn["market"], defn["code"]), 2)
        entry = {
            "code": defn["code"],
            "name": defn["name"],
            "index_file": breadth.day_path(root, defn["market"], defn["code"]),
            "index_bars": len(rows),
            "index_last_date": breadth._fmt_date(rows[-1][0]) if rows else None,
            "index_pct": breadth._pct(rows),
            "block_match": breadth._pick_block(blocks, None, defn["blocks"]),
            "etfs": [],
        }
        for code, market, name in defn["etfs"]:
            path = breadth.day_path(root, market, code)
            etf_rows = breadth.read_day_tail(path, 2)
            entry["etfs"].append({
                "code": code,
                "name": name,
                "exists": os.path.isfile(path),
                "last_date": breadth._fmt_date(etf_rows[-1][0]) if etf_rows else None,
                "pct": breadth._pct(etf_rows),
            })
        report["files"].append(entry)
    calendar = breadth._load_calendar(root) if report["vipdoc"] else []
    report["calendar"] = {
        "symbol": "600000",
        "bars": len(calendar),
        "last_date": breadth._fmt_date(calendar[-1]) if calendar else None,
    }
    hints = []
    if not report["vipdoc"]:
        hints.append("通达信根目录下没有 vipdoc，检查 %s 或设置 BREADTH_TDX" % root)
    if not blocks:
        hints.append("block_zs.dat 未解析出任何板块，成分股名单需用 config/breadth_constituents.json 提供")
    else:
        matched = [item for item in report["files"] if item["block_match"]]
        if len(matched) < len(report["files"]):
            missing = [item["name"] for item in report["files"] if not item["block_match"]]
            hints.append("以下指数在 block_zs.dat 里没有匹配到板块：%s；可在 breadth.json 里用 block_name 指定" % "、".join(missing))
    if calendar and report["files"]:
        dates = [item["index_last_date"] for item in report["files"] if item["index_last_date"]]
        if dates and calendar and max(dates) < breadth._fmt_date(calendar[-1]):
            hints.append("指数日线落后于本地交易日历（日历最新 %s），检查通达信盘后下载" % breadth._fmt_date(calendar[-1]))
    report["hints"] = hints
    _dump(report)
    return 0 if report["vipdoc"] and not hints else 1


def build_parser() -> argparse.ArgumentParser:
    # 目录参数放在父解析器里：``scan --tdx ...`` 与 ``--tdx ... scan`` 都可用。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config-dir", default=argparse.SUPPRESS,
                        help="配置目录（默认 <仓库>/config，可用 BREADTH_CONFIG_DIR 覆盖）")
    common.add_argument("--tdx", default=argparse.SUPPRESS,
                        help="通达信根目录（默认 BREADTH_TDX / TDX_HOME / 部署约定路径）")

    parser = argparse.ArgumentParser(description="指数涨跌 × 成分股涨跌 冰点/沸点监控", parents=[common])
    sub = parser.add_subparsers(dest="command")

    scan = sub.add_parser("scan", parents=[common], help="采集一次并落盘")
    scan.add_argument("--force", action="store_true", help="忽略 5 秒节流")
    scan.set_defaults(func=cmd_scan)

    show = sub.add_parser("show", parents=[common], help="查看当前判定结果")
    show.add_argument("--text", action="store_true", help="打印表格而不是 JSON")
    show.set_defaults(func=cmd_show)

    diagnose = sub.add_parser("diagnose", parents=[common], help="只读诊断：路径 / 日线日期 / 板块名单")
    diagnose.set_defaults(func=cmd_diagnose)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    if not hasattr(args, "config_dir"):
        args.config_dir = None
    if not hasattr(args, "tdx"):
        args.tdx = None
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
