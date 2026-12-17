#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cash_flows 登记 CLI。

支持 CSV 导入、单笔登记、软删除、dry-run、按 ``source_ref`` 幂等、
导入前备份，以及成功后写 ``meta["cash_flow_check:<trade_date>"]``。

用法示例::

    python scripts/migrate_cash_flows.py --db trader_state.db
    python scripts/cash_flow_cli.py import --csv flows.csv --dry-run
    python scripts/cash_flow_cli.py import --csv flows.csv
    python scripts/cash_flow_cli.py add --trade-date 2026-12-17 \\
        --direction DEPOSIT --amount 50000 --note "追加资金"
    python scripts/cash_flow_cli.py delete --source-ref auto:xxxx

CSV 固定列：``trade_date,direction,amount,note,source``；
可选列 ``source_ref``。未提供 ``source_ref`` 时按
``(trade_date, direction, amount, note)`` 生成稳定哈希，保证重复导入幂等。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from readside import calibers  # noqa: E402
from readside.db import (  # noqa: E402
    REQUIRED_COLUMNS,
    count_active_flows,
    default_db_path,
    quote_ident,
    table_columns,
    table_exists,
)

SHANGHAI_TZ = timezone(timedelta(hours=8))
MONEY_QUANT = Decimal("0.01")
AUTO_REF_PREFIX = "auto:"
MIGRATION_HINT = "请先运行 python scripts/migrate_cash_flows.py --db <状态库>"


class CliError(RuntimeError):
    pass


def now_text() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _clean(value) -> str:
    return str(value if value is not None else "").strip()


def auto_source_ref(trade_date: str, direction: str, amount: Decimal, note: str) -> str:
    """内容哈希：同 (日期, 方向, 金额, 备注) 视为同一笔，重复导入跳过。"""
    key = "|".join(
        [
            str(trade_date),
            str(direction),
            str(amount.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)),
            str(note or ""),
        ]
    )
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]
    return AUTO_REF_PREFIX + digest


def parse_amount(value) -> Decimal:
    text = _clean(value).replace(",", "").replace("，", "").replace("¥", "").replace("￥", "")
    if not text:
        raise CliError("amount 不能为空")
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise CliError("amount 不是合法数字: %s" % value) from exc
    amount = amount.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if amount <= 0:
        raise CliError("amount 必须为正数: %s" % value)
    return amount


def parse_record(raw: dict, row_number: int, default_source: str) -> dict:
    trade_date = calibers.trade_date_text(raw.get("trade_date"))
    if trade_date is None:
        raise CliError("第 %s 行 trade_date 非法（需 YYYY-MM-DD）" % row_number)
    direction = _clean(raw.get("direction")).upper()
    if direction not in calibers.DIRECTIONS:
        raise CliError("第 %s 行 direction 必须是 DEPOSIT / WITHDRAW" % row_number)
    amount = parse_amount(raw.get("amount"))
    note = _clean(raw.get("note"))
    source = _clean(raw.get("source")) or default_source
    source_ref = _clean(raw.get("source_ref")) or auto_source_ref(
        trade_date, direction, amount, note
    )
    return {
        "trade_date": trade_date,
        "direction": direction,
        "amount": float(amount),
        "amount_decimal": amount,
        "note": note,
        "source": source,
        "source_ref": source_ref,
        "_row": row_number,
    }


def same_flow(left: dict, right: dict) -> bool:
    return (
        left["trade_date"] == right["trade_date"]
        and left["direction"] == right["direction"]
        and left["amount_decimal"] == right["amount_decimal"]
        and left["note"] == right["note"]
    )


def dedupe_records(records: list[dict]) -> tuple[list[dict], list[dict]]:
    """按 source_ref 去重；同一 ref 内容冲突时报错，避免静默覆盖。"""
    seen: dict[str, dict] = {}
    unique: list[dict] = []
    duplicates: list[dict] = []
    for record in records:
        ref = record["source_ref"]
        if ref in seen:
            if not same_flow(seen[ref], record):
                raise CliError(
                    "CSV 内 source_ref 冲突（第 %s 行与第 %s 行）：%s"
                    % (seen[ref].get("_row"), record.get("_row"), ref)
                )
            duplicates.append(record)
            continue
        seen[ref] = record
        unique.append(record)
    return unique, duplicates


def load_csv(path: str | Path, default_source: str) -> list[dict]:
    csv_path = Path(path).expanduser()
    if not csv_path.is_file():
        raise CliError("CSV 不存在: %s" % csv_path)
    records = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        headers = [_clean(name) for name in (reader.fieldnames or [])]
        if reader.fieldnames:
            reader.fieldnames = headers
        missing = {"trade_date", "direction", "amount"} - set(headers)
        if missing:
            raise CliError("CSV 缺少列: %s" % ", ".join(sorted(missing)))
        for row_number, row in enumerate(reader, start=2):
            if not any(_clean(value) for value in row.values()):
                continue
            records.append(parse_record(row, row_number, default_source))
    return records


def connect_rw(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path).expanduser()
    if not path.is_file():
        raise CliError("状态库不存在: %s" % path)
    conn = sqlite3.connect(str(path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.isolation_level = None  # 手动管理事务
    return conn


def has_unique_source_ref(conn: sqlite3.Connection) -> bool:
    for index in conn.execute("PRAGMA index_list(cash_flows)").fetchall():
        if not index["unique"]:
            continue
        columns = [
            row["name"]
            for row in conn.execute(
                "PRAGMA index_info(%s)" % quote_ident(index["name"])
            ).fetchall()
        ]
        if columns == ["source_ref"]:
            return True
    return False


def require_writable_schema(conn: sqlite3.Connection) -> None:
    missing = [
        name
        for name in REQUIRED_COLUMNS["cash_flows"]
        if name not in table_columns(conn, "cash_flows")
    ]
    if not table_exists(conn, "cash_flows") or missing:
        detail = "、".join(missing) if missing else "cash_flows"
        raise CliError("数据层未升级（缺少 %s）；%s" % (detail, MIGRATION_HINT))
    if not has_unique_source_ref(conn):
        raise CliError("cash_flows 缺少 source_ref 唯一索引；%s" % MIGRATION_HINT)
    meta_missing = [name for name in ("key", "value") if name not in table_columns(conn, "meta")]
    if not table_exists(conn, "meta") or meta_missing:
        raise CliError("数据层未升级（meta 表不可写）；%s" % MIGRATION_HINT)


def backup_database(db_path: str | Path) -> str:
    """用 SQLite backup API 做一致性备份（兼容 WAL）。"""
    source_path = Path(db_path).expanduser().resolve()
    stamp = datetime.now(SHANGHAI_TZ).strftime("%Y%m%d-%H%M%S-%f")
    target_path = source_path.with_name(source_path.name + ".bak." + stamp)
    src = sqlite3.connect(str(source_path), timeout=5)
    dst = sqlite3.connect(str(target_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return str(target_path)


def existing_source_refs(conn: sqlite3.Connection, refs: list[str]) -> set[str]:
    result: set[str] = set()
    unique = list(dict.fromkeys(refs))
    for start in range(0, len(unique), 400):
        chunk = unique[start:start + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT source_ref FROM cash_flows WHERE source_ref IN (%s) LIMIT ?" % placeholders,
            tuple(chunk) + (len(chunk),),
        ).fetchall()
        result.update(str(row["source_ref"]) for row in rows)
    return result


def first_equity_date(conn: sqlite3.Connection):
    if not table_exists(conn, "equity"):
        return None
    if "date" not in table_columns(conn, "equity"):
        return None
    row = conn.execute(
        "SELECT date FROM equity WHERE date IS NOT NULL ORDER BY date ASC LIMIT 1"
    ).fetchone()
    return str(row["date"]) if row else None


def fetch_flows(conn: sqlite3.Connection, after_date: str, end_date: str) -> list[dict]:
    cols = table_columns(conn, "cash_flows")
    select = ["trade_date", "direction", "amount"]
    select.append("deleted_at" if "deleted_at" in cols else "NULL AS deleted_at")
    where = ["trade_date > ?", "trade_date <= ?"]
    if "deleted_at" in cols:
        where.append("(deleted_at IS NULL OR deleted_at='')")
    sql = (
        "SELECT %s FROM cash_flows WHERE %s ORDER BY trade_date ASC LIMIT 5000"
        % (", ".join(select), " AND ".join(where))
    )
    rows = conn.execute(sql, (str(after_date), str(end_date))).fetchall()
    return [dict(row) for row in rows]


def compute_cum(conn: sqlite3.Connection, trade_date: str) -> dict:
    """复算某日累计净入金；基准日未建立时返回 None，不按 0 处理。"""
    first = first_equity_date(conn)
    base = calibers.base_date_for(first)
    if base is None:
        return {"base_date": None, "cum_net_flow": None}
    flows = fetch_flows(conn, base.isoformat(), trade_date)
    return {
        "base_date": base.isoformat(),
        "cum_net_flow": calibers.cum_net_flow(flows, trade_date, base),
    }


def write_check(conn: sqlite3.Connection, trade_date: str, marker: dict) -> None:
    meta_cols = table_columns(conn, "meta")
    payload = json.dumps(marker, ensure_ascii=False)
    if "updated_at" in meta_cols:
        conn.execute(
            "INSERT INTO meta(key, value, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            ("cash_flow_check:" + trade_date, payload, now_text()),
        )
    else:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("cash_flow_check:" + trade_date, payload),
        )


def insert_record(conn: sqlite3.Connection, record: dict) -> int:
    cursor = conn.execute(
        "INSERT INTO cash_flows(trade_date, direction, amount, note, source, "
        "source_ref, created_at, deleted_at) VALUES(?,?,?,?,?,?,?,NULL) "
        "ON CONFLICT(source_ref) DO NOTHING",
        (
            record["trade_date"],
            record["direction"],
            record["amount"],
            record["note"],
            record["source"],
            record["source_ref"],
            now_text(),
        ),
    )
    return 1 if cursor.rowcount and cursor.rowcount > 0 else 0


def run_import(
    db_path: str | Path,
    records: list[dict],
    dry_run: bool,
    source_label: str,
) -> dict:
    unique, file_duplicates = dedupe_records(records)
    conn = connect_rw(db_path)
    try:
        require_writable_schema(conn)
        existing = existing_source_refs(conn, [record["source_ref"] for record in unique])
        to_add = [record for record in unique if record["source_ref"] not in existing]
        existing_skipped = len(unique) - len(to_add)

        input_count_by_date: dict[str, int] = {}
        for record in records:
            input_count_by_date[record["trade_date"]] = (
                input_count_by_date.get(record["trade_date"], 0) + 1
            )
        would_add_by_date: dict[str, int] = {}
        for record in to_add:
            would_add_by_date[record["trade_date"]] = (
                would_add_by_date.get(record["trade_date"], 0) + 1
            )

        if dry_run:
            dates = {}
            running_delta = Decimal("0")
            for trade_date in sorted(input_count_by_date):
                current_rows = count_active_flows(conn, trade_date) or 0
                cum_info = compute_cum(conn, trade_date)
                current_cum = cum_info["cum_net_flow"]
                running_delta += sum(
                    (
                        calibers.flow_signed_amount(record) or Decimal("0")
                        for record in to_add
                        if record["trade_date"] == trade_date
                    ),
                    Decimal("0"),
                )
                dates[trade_date] = {
                    "rows_current": current_rows,
                    "rows_would_add": would_add_by_date.get(trade_date, 0),
                    "rows_after": current_rows + would_add_by_date.get(trade_date, 0),
                    "cum_net_flow_before": current_cum,
                    "cum_net_flow_after": (
                        None
                        if current_cum is None
                        else calibers.money(Decimal(str(current_cum)) + running_delta)
                    ),
                    "base_date": cum_info["base_date"],
                }
            return {
                "status": "ok",
                "dry_run": True,
                "db": str(Path(db_path).expanduser()),
                "source": source_label,
                "rows_total": len(records),
                "rows_would_add": len(to_add),
                "rows_skipped": existing_skipped + len(file_duplicates),
                "file_duplicate_skipped": len(file_duplicates),
                "backup": None,
                "dates": dates,
            }

        backup_path = backup_database(db_path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            added_by_date: dict[str, int] = {}
            for record in to_add:
                inserted = insert_record(conn, record)
                if inserted:
                    added_by_date[record["trade_date"]] = (
                        added_by_date.get(record["trade_date"], 0) + 1
                    )

            checks = {}
            for trade_date in sorted(input_count_by_date):
                rows_count = count_active_flows(conn, trade_date) or 0
                cum_info = compute_cum(conn, trade_date)
                marker = {
                    "rows": rows_count,
                    "cum_net_flow": cum_info["cum_net_flow"],
                    "checked_at": now_text(),
                    "source": source_label,
                    "base_date": cum_info["base_date"],
                    "rows_added": added_by_date.get(trade_date, 0),
                    "rows_skipped": input_count_by_date[trade_date]
                    - added_by_date.get(trade_date, 0),
                }
                write_check(conn, trade_date, marker)
                checks[trade_date] = marker
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        return {
            "status": "ok",
            "dry_run": False,
            "db": str(Path(db_path).expanduser()),
            "source": source_label,
            "backup": backup_path,
            "rows_total": len(records),
            "rows_added": sum(added_by_date.values()),
            "rows_skipped": len(records) - sum(added_by_date.values()),
            "file_duplicate_skipped": len(file_duplicates),
            "checks": checks,
        }
    finally:
        conn.close()


def run_check(db_path: str | Path, trade_date: str, source_label: str) -> dict:
    """确认某交易日已核对（rows=0 也写键），用于区分“0 笔”与“还没核对”。"""
    normalized = calibers.trade_date_text(trade_date)
    if normalized is None:
        raise CliError("trade_date 非法（需 YYYY-MM-DD）: %s" % trade_date)
    conn = connect_rw(db_path)
    try:
        require_writable_schema(conn)
        rows_count = count_active_flows(conn, normalized) or 0
        cum_info = compute_cum(conn, normalized)
        marker = {
            "rows": rows_count,
            "cum_net_flow": cum_info["cum_net_flow"],
            "checked_at": now_text(),
            "source": source_label,
            "base_date": cum_info["base_date"],
            "rows_added": 0,
            "rows_skipped": 0,
        }
        conn.execute("BEGIN IMMEDIATE")
        try:
            write_check(conn, normalized, marker)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {
            "status": "ok",
            "db": str(Path(db_path).expanduser()),
            "trade_date": normalized,
            "check": marker,
        }
    finally:
        conn.close()


def run_delete(db_path: str | Path, source_ref: str) -> dict:
    conn = connect_rw(db_path)
    try:
        require_writable_schema(conn)
        row = conn.execute(
            "SELECT trade_date FROM cash_flows WHERE source_ref=? LIMIT 1",
            (source_ref,),
        ).fetchone()
        if row is None:
            raise CliError("source_ref 不存在: %s" % source_ref)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE cash_flows SET deleted_at=? WHERE source_ref=? "
                "AND (deleted_at IS NULL OR deleted_at='')",
                (now_text(), source_ref),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {
            "status": "ok",
            "source_ref": source_ref,
            "trade_date": str(row["trade_date"]),
            "soft_deleted": True,
            "message": "已软删除；当日核对标记保留旧值，读侧将显示“待核对”",
        }
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="cash_flows 出入金登记 CLI（只写流水与核对标记）")
    subparsers = parser.add_subparsers(dest="command", required=True)

    importer = subparsers.add_parser("import", help="从 CSV 导入出入金流水")
    importer.add_argument("--csv", required=True, help="CSV 文件路径")
    importer.add_argument("--db", default=default_db_path(), help="状态库路径")
    importer.add_argument("--dry-run", action="store_true", help="只输出影响，不写库、不备份")
    importer.add_argument("--source", default=None, help="登记来源；默认 csv:<文件名>")

    adder = subparsers.add_parser("add", help="登记单笔出入金")
    adder.add_argument("--trade-date", required=True, help="交易日期 YYYY-MM-DD")
    adder.add_argument("--direction", required=True, help="DEPOSIT 或 WITHDRAW")
    adder.add_argument("--amount", required=True, help="金额（恒正）")
    adder.add_argument("--note", default="", help="备注")
    adder.add_argument("--source", default="script", help="登记来源")
    adder.add_argument("--source-ref", default=None, help="幂等键；缺省按内容生成")
    adder.add_argument("--db", default=default_db_path(), help="状态库路径")
    adder.add_argument("--dry-run", action="store_true", help="只输出影响，不写库、不备份")

    deleter = subparsers.add_parser("delete", help="按 source_ref 软删除")
    deleter.add_argument("--source-ref", required=True, help="幂等键")
    deleter.add_argument("--db", default=default_db_path(), help="状态库路径")

    checker = subparsers.add_parser("check", help="确认某交易日已核对（可确认 0 笔）")
    checker.add_argument("--trade-date", required=True, help="交易日期 YYYY-MM-DD")
    checker.add_argument("--source", default="check", help="核对来源")
    checker.add_argument("--db", default=default_db_path(), help="状态库路径")

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            csv_path = Path(args.csv).expanduser()
            source_label = args.source or ("csv:%s" % csv_path.name)
            records = load_csv(csv_path, source_label)
            result = run_import(args.db, records, args.dry_run, source_label)
        elif args.command == "add":
            record = parse_record(
                {
                    "trade_date": args.trade_date,
                    "direction": args.direction,
                    "amount": args.amount,
                    "note": args.note,
                    "source": args.source,
                    "source_ref": args.source_ref,
                },
                row_number=1,
                default_source=args.source,
            )
            result = run_import(args.db, [record], args.dry_run, args.source)
        elif args.command == "delete":
            result = run_delete(args.db, args.source_ref)
        elif args.command == "check":
            result = run_check(args.db, args.trade_date, args.source)
        else:  # pragma: no cover - argparse 已限制
            raise CliError("未知命令: %s" % args.command)
    except (CliError, sqlite3.Error, OSError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
