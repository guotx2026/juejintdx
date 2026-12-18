#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""池配置 CLI：list / add / remove / update。

设计约束
    * **不直接改 ``pools`` 表或终端标的池**。写操作只往
      ``meta.pool_request`` 投递请求，由策略进程校验并执行
      （``pools`` 表、``universe_set``、``.blk`` 回写都由策略完成）。
    * 策略运行中约 3 秒内消费；策略没运行时请求会保留，下次启动执行。
    * ``list`` 是纯只读查询，不会创建表、不会写库。

用法::

    python scripts/pool_cli.py list
    python scripts/pool_cli.py list --symbols
    python scripts/pool_cli.py add --pool 池A --symbol 600000 --symbol 000001
    python scripts/pool_cli.py remove --pool 池A --symbol 600000
    python scripts/pool_cli.py update --pool 池A --max-symbols 3 --buy-amount 12000 \\
        --take-profit 8% --stop-loss 4% --blk-file A.blk
    python scripts/pool_cli.py update --pool 池C --create --max-symbols 2
    python scripts/pool_cli.py update --pool 池A --new-name 池A2

``--wait 10`` 会等待策略回写 ``meta.pool_request_result`` 并输出执行结果。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pool_ops  # noqa: E402
from readside.db import (  # noqa: E402
    DatabaseUnavailable,
    connect_ro,
    select_columns,
    table_exists,
)
from state_store import Store, db_path  # noqa: E402
from tdx_blocks import read_blk_file, resolve_blk_path  # noqa: E402

TDX_DIR_DEFAULT = r"D:\TradePrograms\new_tdx\T0002\blocknew"
POOL_FIELDS = (
    "pool_name",
    "max_symbols",
    "buy_amount",
    "take_profit",
    "stop_loss",
    "trail_trigger",
    "trail_drawdown",
    "blk_file",
    "updated_at",
)


class CliError(RuntimeError):
    pass


def _meta(conn: sqlite3.Connection, key: str, default=None):
    if not table_exists(conn, "meta"):
        return default
    row = conn.execute("SELECT value FROM meta WHERE key=? LIMIT 1", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return default


def _read_pools(db: str):
    """只读方式读取池参数 + 名称缓存相关 meta。"""
    path = Path(db).expanduser()
    if not path.is_file():
        raise CliError("状态库不存在: %s" % path)
    try:
        conn = connect_ro(path)
    except DatabaseUnavailable as exc:
        raise CliError(str(exc))
    try:
        if not table_exists(conn, "pools"):
            return [], {}
        select = select_columns(conn, "pools", POOL_FIELDS)
        rows = conn.execute(
            "SELECT %s FROM pools ORDER BY pool_name ASC LIMIT ?" % select, (200,)
        ).fetchall()
        data = {key: _meta(conn, key) for key in (
            "tdx_dir",
            "pool_sizes",
            "pool_request",
            pool_ops.RESULT_KEY,
        )}
        return [dict(row) for row in rows], data
    finally:
        conn.close()


def run_list(db: str, include_symbols: bool = False) -> dict:
    rows, meta = _read_pools(db)
    tdx_dir = (meta.get("tdx_dir") or TDX_DIR_DEFAULT).strip()
    sizes = meta.get("pool_sizes") or {}
    items = []
    for row in rows:
        name = str(row.get("pool_name") or "")
        blk_file = (row.get("blk_file") or "").strip() or (name + ".blk")
        path = resolve_blk_path(tdx_dir, blk_file)
        members = None
        if path:
            try:
                members = read_blk_file(path)[0]
            except OSError:
                members = None
        item = dict(row)
        item["blk_file_effective"] = blk_file
        item["blk_path"] = path
        item["blk_member_count"] = len(members) if members is not None else None
        item["symbol_count_reported"] = (sizes or {}).get(name)
        if include_symbols:
            item["blk_members"] = members
        items.append(item)
    return {
        "status": "ok",
        "db": str(Path(db).expanduser()),
        "tdx_dir": tdx_dir,
        "pools": items,
        "pending_request": meta.get(pool_ops.REQUEST_KEY),
        "last_result": meta.get(pool_ops.RESULT_KEY),
    }


def _open_store(db: str) -> Store:
    """写请求用；seed=False 避免空库被自动塞入示例池。"""
    path = Path(db).expanduser()
    if not path.is_file():
        raise CliError("状态库不存在: %s" % path)
    return Store(str(path), seed=False)


def _pool_names(store: Store) -> set:
    return {row["pool_name"] for row in store.load_pools()}


def _wait_result(store: Store, stamp: float, timeout: float) -> dict | None:
    if timeout <= 0:
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = store.get_meta(pool_ops.RESULT_KEY)
        if isinstance(result, dict):
            try:
                applied = float(result.get("ts") or 0)
            except (TypeError, ValueError):
                applied = 0
            if applied >= stamp:
                return result
        time.sleep(0.5)
    return {
        "status": "timeout",
        "message": "等待 %.1fs 仍未看到策略执行结果；策略可能未运行" % timeout,
    }


def _submit(store: Store, action: str, pool: str, wait: float = 0.0, **kwargs) -> dict:
    request = {
        "ts": time.time(),
        "action": action,
        "pool": pool,
        "source": "pool_cli",
    }
    request.update({key: value for key, value in kwargs.items() if value is not None})
    try:
        pool_ops.validate_request(request)
    except pool_ops.PoolRequestError as exc:
        raise CliError(str(exc))
    store.set_meta(pool_ops.REQUEST_KEY, request)
    result = _wait_result(store, request["ts"], wait)
    output = {
        "status": "submitted",
        "db": store.path,
        "request": request,
        "hint": "策略运行中约 3 秒内执行；未运行则下次启动时执行。结果见 meta.pool_request_result",
    }
    if result is not None:
        output["result"] = result
    return output


def run_add(db: str, pool: str, symbol_args, wait: float = 0) -> dict:
    symbols, invalid = pool_ops.normalize_symbols(symbol_args)
    if invalid:
        raise CliError("无法识别的代码: %s" % ", ".join(invalid))
    if not symbols:
        raise CliError("add 至少需要一个 --symbol")
    store = _open_store(db)
    try:
        if pool not in _pool_names(store):
            raise CliError("池 %s 不在参数表里；新建请先 update --create" % pool)
        return _submit(store, "add", pool, symbols=symbols, wait=wait)
    finally:
        store.close()


def run_remove(db: str, pool: str, symbol_args, wait: float = 0) -> dict:
    symbols, invalid = pool_ops.normalize_symbols(symbol_args)
    if invalid:
        raise CliError("无法识别的代码: %s" % ", ".join(invalid))
    if not symbols:
        raise CliError("remove 至少需要一个 --symbol")
    store = _open_store(db)
    try:
        if pool not in _pool_names(store):
            raise CliError("池 %s 不在参数表里" % pool)
        return _submit(store, "remove", pool, symbols=symbols, wait=wait)
    finally:
        store.close()


def _parse_percent(text, field: str) -> float:
    raw = str(text).strip()
    try:
        value = float(raw[:-1]) / 100.0 if raw.endswith("%") else float(raw)
    except ValueError:
        raise CliError("%s 不是合法百分比: %s" % (field, text))
    if not raw.endswith("%") and value > 1:
        value = value / 100.0
    return value


def run_update(db: str, args) -> dict:
    params = {}
    if args.max_symbols is not None:
        params["max_symbols"] = args.max_symbols
    if args.buy_amount is not None:
        params["buy_amount"] = args.buy_amount
    if args.take_profit is not None:
        params["take_profit"] = _parse_percent(args.take_profit, "take_profit")
    if args.stop_loss is not None:
        params["stop_loss"] = _parse_percent(args.stop_loss, "stop_loss")
    if args.trail_trigger is not None:
        params["trail_trigger"] = _parse_percent(args.trail_trigger, "trail_trigger")
    if args.trail_drawdown is not None:
        params["trail_drawdown"] = _parse_percent(args.trail_drawdown, "trail_drawdown")
    if args.blk_file is not None:
        params["blk_file"] = args.blk_file
    try:
        params = pool_ops.validate_params(params)
    except pool_ops.PoolRequestError as exc:
        raise CliError(str(exc))

    if not params and not args.new_name and not args.create:
        raise CliError("没有要修改的字段（至少给一个参数，或 --new-name，或 --create）")

    store = _open_store(db)
    try:
        names = _pool_names(store)
        if args.pool not in names and not args.create:
            raise CliError("池 %s 不在参数表里；新建请加 --create" % args.pool)
        if args.new_name and args.new_name in names:
            raise CliError("目标池名 %s 已存在" % args.new_name)
        return _submit(
            store,
            "update",
            args.pool,
            params=params or None,
            new_name=args.new_name,
            allow_create=bool(args.create),
            wait=args.wait,
        )
    finally:
        store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="池配置 CLI（写 meta.pool_request，由策略执行；不直接改表）"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    lister = subparsers.add_parser("list", help="列出池参数与 .blk 成分数量")
    lister.add_argument("--db", default=db_path(), help="状态库路径")
    lister.add_argument("--symbols", action="store_true", help="同时输出 .blk 里的代码")

    adder = subparsers.add_parser("add", help="把代码加入池（终端 + .blk）")
    adder.add_argument("--pool", required=True, help="目标池名")
    adder.add_argument("--symbol", action="append", required=True, help="代码，可重复")
    adder.add_argument("--db", default=db_path(), help="状态库路径")
    adder.add_argument("--wait", type=float, default=0, help="等待策略执行的秒数")

    remover = subparsers.add_parser("remove", help="把代码从池中移除（终端 + .blk）")
    remover.add_argument("--pool", required=True, help="目标池名")
    remover.add_argument("--symbol", action="append", required=True, help="代码，可重复")
    remover.add_argument("--db", default=db_path(), help="状态库路径")
    remover.add_argument("--wait", type=float, default=0, help="等待策略执行的秒数")

    updater = subparsers.add_parser("update", help="改参数 / 重命名 / 新建池")
    updater.add_argument("--pool", required=True, help="池名")
    updater.add_argument("--new-name", default=None, help="重命名为新池名")
    updater.add_argument("--max-symbols", type=int, default=None, help="可交易股票数")
    updater.add_argument("--buy-amount", type=float, default=None, help="单只买入金额")
    updater.add_argument("--take-profit", default=None, help="止盈：8 / 8%% / 0.08")
    updater.add_argument("--stop-loss", default=None, help="止损：4 / 4%% / 0.04")
    updater.add_argument("--trail-trigger", default=None, help="回落触发：10%% / 0.10")
    updater.add_argument("--trail-drawdown", default=None, help="回落幅度：3%% / 0.03")
    updater.add_argument("--blk-file", default=None, help="该池对应的通达信 .blk 文件名")
    updater.add_argument("--create", action="store_true", help="池不存在时按默认参数新建")
    updater.add_argument("--db", default=db_path(), help="状态库路径")
    updater.add_argument("--wait", type=float, default=0, help="等待策略执行的秒数")

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            result = run_list(args.db, include_symbols=args.symbols)
        elif args.command == "add":
            result = run_add(args.db, args.pool, args.symbol, wait=args.wait)
        elif args.command == "remove":
            result = run_remove(args.db, args.pool, args.symbol, wait=args.wait)
        elif args.command == "update":
            result = run_update(args.db, args)
        else:  # pragma: no cover - argparse 已限制
            raise CliError("未知命令: %s" % args.command)
    except (CliError, sqlite3.Error, OSError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
