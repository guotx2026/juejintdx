#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动选股结果：五级漏斗 / ZTHC 旧链路导入、前向收益、成功率与漏斗转化率、自动进池开关。

用法::

    # 1) 导入（默认同时读工作台五级 blk/ebk、ZTHC 报告/历史、盘中信号、工作台 data.db）
    python scripts/pick_stats.py import --dir "C:\\Users\\guotx\\Documents\\deepseekharness\\自动选股"

    # 只导漏斗（指定日期，便于回补）
    python scripts/pick_stats.py import --blocknew-dir "D:\\TradePrograms\\new_tdx\\T0002\\blocknew" --date 20261217

    # 2) 用本地通达信日线算入选后 1/3/5/10 日涨跌与回撤
    python scripts/pick_stats.py refresh --tdx D:\\TradePrograms\\new_tdx --batch funnel

    # 3) 收益统计 + 漏斗转化率
    python scripts/pick_stats.py stats --batch funnel --group-by level
    python scripts/pick_stats.py stats --batch zthc
    python scripts/pick_stats.py stats --batch funnel --from 2026-12-01 --to 2026-12-31

    # 4) 自动进池开关（默认关闭；来源默认 focus，可切 shrink）
    python scripts/pick_stats.py feed status
    python scripts/pick_stats.py feed enable --pool 池C
    python scripts/pick_stats.py feed enable --pool 池C --source shrink
    python scripts/pick_stats.py feed apply --dry-run
    python scripts/pick_stats.py feed disable

写操作只写状态库；进池通过 ``meta.pool_request`` 交给策略执行，脚本不直接改
``pools`` 表、终端标的池或通达信 ``.blk``。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auto_picks  # noqa: E402
import pool_ops  # noqa: E402
from state_store import Store, db_path  # noqa: E402


class CliError(RuntimeError):
    pass


def _parse_horizons(text):
    if not text:
        return list(auto_picks.DEFAULT_HORIZONS)
    values = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            values.append(int(part))
        except ValueError:
            raise CliError("horizons 不是整数列表: %s" % text)
    if not values:
        raise CliError("horizons 不能为空")
    return sorted(set(values))


def _open_store(db):
    path = Path(db).expanduser()
    if not path.is_file():
        raise CliError("状态库不存在: %s" % path)
    return Store(str(path), seed=False)


def _resolve_tdx(db, explicit):
    if explicit:
        return auto_picks.resolve_tdx_root(explicit)
    env = (os.environ.get("TDX_HOME") or "").strip()
    if env:
        return auto_picks.resolve_tdx_root(env)
    saved = auto_picks._read_meta_ro(db, "tdx_dir")
    if isinstance(saved, str) and saved.strip():
        return auto_picks.resolve_tdx_root(saved)
    return auto_picks.DEFAULT_TDX_ROOT


def _wait_feed(store, stamp, timeout):
    if timeout <= 0:
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = store.get_meta(pool_ops.RESULT_KEY) or {}
        if isinstance(result, dict):
            try:
                applied = float(result.get("ts") or 0)
            except (TypeError, ValueError):
                applied = 0
            if applied >= stamp:
                return result
        time.sleep(0.5)
    return {"status": "timeout", "message": "等待 %.1fs 仍未看到策略执行结果" % timeout}


def run_import(args):
    store = _open_store(args.db)
    try:
        tdx = _resolve_tdx(args.db, args.tdx)
        picker_db = args.picker_db
        if picker_db is None and args.dir:
            candidate = Path(args.dir).expanduser() / "data.db"
            if candidate.is_file():
                picker_db = str(candidate)
        ebk_dir = args.ebk_dir
        if ebk_dir is None and args.dir:
            candidate = Path(args.dir).expanduser() / "选股输出"
            if candidate.is_dir():
                ebk_dir = str(candidate)
        blocknew_dir = args.blocknew_dir or os.path.join(tdx, "T0002", "blocknew")
        result = auto_picks.import_all(
            store,
            picker_dir=args.dir,
            blocknew_dir=blocknew_dir,
            ebk_dir=ebk_dir,
            picker_db=picker_db,
            tdx_root=tdx,
            date=args.date,
            dry_run=args.dry_run,
        )
        result["status"] = "ok"
        result["db"] = store.path
        if not args.dry_run and not args.no_feed:
            result["feed"] = auto_picks.feed_apply(store, tdx_root=tdx)
        return result
    finally:
        store.close()


def run_refresh(args):
    store = _open_store(args.db)
    try:
        tdx = _resolve_tdx(args.db, args.tdx)
        result = auto_picks.refresh_returns(
            store,
            tdx,
            horizons=_parse_horizons(args.horizons),
            batch=args.batch,
            level=args.level,
            date_from=args.date_from,
            date_to=args.date_to,
        )
        result["tdx_root"] = tdx
        result["db"] = store.path
        return result
    finally:
        store.close()


def run_stats(args):
    if args.refresh:
        store = _open_store(args.db)
        try:
            refresh = auto_picks.refresh_returns(
                store,
                _resolve_tdx(args.db, args.tdx),
                horizons=_parse_horizons(args.horizons),
                batch=args.batch,
                level=args.level,
                date_from=args.date_from,
                date_to=args.date_to,
            )
        finally:
            store.close()
    else:
        refresh = None
    result = auto_picks.pick_stats(
        args.db,
        batch=args.batch,
        level=args.level,
        date_from=args.date_from,
        date_to=args.date_to,
        horizons=_parse_horizons(args.horizons),
        target_pct=args.target,
        min_samples=args.min_samples,
        min_days=args.min_days,
        group_by=args.group_by,
    )
    if refresh is not None:
        result["refresh"] = refresh
    return result


def run_feed(args):
    if args.action == "status":
        config = auto_picks.get_feed_config(args.db)
        return {
            "status": "ok",
            "default": not config["enabled"],
            "config": config,
            "last": auto_picks._read_meta_ro(args.db, auto_picks.FEED_LAST_KEY),
            "db": str(Path(args.db).expanduser()),
            "hint": "默认关闭；来源默认 focus(GZCH)，可 --source shrink(SLCH)",
        }
    store = _open_store(args.db)
    try:
        if args.action in ("enable", "disable"):
            config = auto_picks.set_feed_config(
                store,
                enabled=args.action == "enable",
                pool=args.pool,
                source=args.source,
                max_age_days=args.max_age_days,
            )
            return {"status": "ok", "config": config, "db": store.path}
        tdx = _resolve_tdx(args.db, args.tdx)
        result = auto_picks.feed_apply(
            store, tdx_root=tdx, pick_date=args.date, dry_run=args.dry_run
        )
        if result.get("status") == "submitted" and not args.dry_run and args.wait > 0:
            request = store.get_meta(pool_ops.REQUEST_KEY) or {}
            result["wait"] = _wait_feed(store, float(request.get("ts") or 0), args.wait)
        result["db"] = store.path
        return result
    finally:
        store.close()


def build_parser():
    parser = argparse.ArgumentParser(
        description="自动选股五级漏斗/ZTHC 接入：导入、前向收益、漏斗转化率、自动进池开关"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    importer = sub.add_parser("import", help="导入五级 blk/ebk、ZTHC 报告/历史、盘中信号")
    importer.add_argument("--dir", default=None, help="自动选股程序目录（含 报告/历史/日志/data.db）")
    importer.add_argument(
        "--blocknew-dir",
        default=None,
        help="通达信 blocknew 目录（默认 <tdx>\\T0002\\blocknew）",
    )
    importer.add_argument("--ebk-dir", default=None, help="选股输出目录（默认 <dir>\\选股输出）")
    importer.add_argument("--picker-db", default=None, help="工作台 data.db（默认 <dir>\\data.db）")
    importer.add_argument("--date", default=None, help="漏斗快照日 YYYYMMDD；默认取来源文件 mtime")
    importer.add_argument("--tdx", default=None, help="通达信根目录（补名称/板块名）")
    importer.add_argument("--db", default=db_path(), help="状态库路径")
    importer.add_argument("--dry-run", action="store_true", help="只解析不写库")
    importer.add_argument("--no-feed", action="store_true", help="即使开关打开也不投递")

    refresher = sub.add_parser("refresh", help="用本地日线计算前向收益")
    refresher.add_argument("--tdx", default=None, help="通达信根目录")
    refresher.add_argument("--db", default=db_path(), help="状态库路径")
    refresher.add_argument("--batch", default=None, choices=auto_picks.BATCHES)
    refresher.add_argument("--level", default=None, choices=auto_picks.LEVELS)
    refresher.add_argument("--from", dest="date_from", default=None)
    refresher.add_argument("--to", dest="date_to", default=None)
    refresher.add_argument("--horizons", default="1,3,5,10")

    stats = sub.add_parser("stats", help="收益统计 + 漏斗转化率")
    stats.add_argument("--db", default=db_path(), help="状态库路径")
    stats.add_argument("--batch", default=None, choices=auto_picks.BATCHES)
    stats.add_argument("--level", default=None, choices=auto_picks.LEVELS)
    stats.add_argument("--from", dest="date_from", default=None)
    stats.add_argument("--to", dest="date_to", default=None)
    stats.add_argument("--horizons", default="1,3,5,10")
    stats.add_argument(
        "--group-by",
        dest="group_by",
        default="batch",
        choices=("batch", "month", "date", "source", "level"),
        help="收益分组维度，默认按批次",
    )
    stats.add_argument(
        "--target", type=float, default=auto_picks.DEFAULT_TARGET_PCT,
        help="命中阈值：区间最高价相对入选价涨幅 >= 该百分比（默认 2）",
    )
    stats.add_argument(
        "--min-samples", type=int, default=auto_picks.DEFAULT_MIN_SAMPLES,
        help="收益统计少于该样本数只报 n（默认 5）",
    )
    stats.add_argument(
        "--min-days", type=int, default=auto_picks.DEFAULT_MIN_DAYS,
        help="漏斗转化率至少需要多少个有候选的交易日（默认 5）",
    )
    stats.add_argument("--refresh", action="store_true", help="统计前先重算前向收益")
    stats.add_argument("--tdx", default=None, help="配合 --refresh 的通达信根目录")

    feed = sub.add_parser("feed", help="漏斗结果自动进池开关（默认关闭）")
    feed.add_argument("action", choices=("status", "enable", "disable", "apply"))
    feed.add_argument("--db", default=db_path(), help="状态库路径")
    feed.add_argument("--pool", default=None, help="目标池名（enable 必填）")
    feed.add_argument(
        "--source", default=None, choices=tuple(auto_picks.FEED_SOURCES),
        help="进池来源：focus=GZCH（默认），shrink=SLCH",
    )
    feed.add_argument("--max-age-days", type=int, default=None, help="最多允许几个交易日前的快照")
    feed.add_argument("--date", default=None, help="apply 指定漏斗快照日 YYYYMMDD")
    feed.add_argument("--tdx", default=None, help="通达信根目录（判断快照新旧）")
    feed.add_argument("--dry-run", action="store_true", help="只展示将要投递的代码")
    feed.add_argument("--wait", type=float, default=0, help="等待策略执行结果的秒数")

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            result = run_import(args)
        elif args.command == "refresh":
            result = run_refresh(args)
        elif args.command == "stats":
            result = run_stats(args)
        elif args.command == "feed":
            result = run_feed(args)
        else:  # pragma: no cover
            raise CliError("未知命令: %s" % args.command)
    except (
        CliError,
        auto_picks.AutoPickError,
        pool_ops.PoolRequestError,
        sqlite3.Error,
        OSError,
    ) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
