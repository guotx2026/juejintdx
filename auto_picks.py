# -*- coding: utf-8 -*-
"""自动选股（涨停回踩）结果接入：解析 → stock_picks → 前向收益 → 可选进池。

设计边界
    * **只读原程序产物**：报告、历史 .blk、盘中信号日志、可选的 data.db；
      不修改原程序、不重写它写出的 ``ZTHC.blk``，也不改变它的运行方式。
    * **板块沿用现有机制**：读取 .blk 用 :mod:`tdx_blocks`；进池走
      ``meta.pool_request``，由策略进程执行并回写 .blk，本模块不直接写板块文件。
    * **默认不交易**：``meta.auto_pick_feed`` 不存在或 ``enabled=false`` 时，
      导入只落库；只有显式打开开关才会把最近一批选股投递到指定池。

数据表
    ``stock_picks``          每条入选记录（选股日、代码、名称、入选价、触发条件、
                             来源批次、原始文件路径、原始指标 JSON）
    ``stock_pick_returns``   入选后 1/3/5/10 个交易日的前向收益与回撤，按需重算

前向收益口径见 ``docs/integration/auto-picks.md``。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import struct
import time
from pathlib import Path

import pool_ops
from tdx_blocks import parse_tdx_code, read_blk_file

BATCH_CLOSE = "close"
BATCH_INTRADAY = "intraday"
BATCH_CANDIDATE = "candidate"
BATCHES = (BATCH_CLOSE, BATCH_INTRADAY, BATCH_CANDIDATE)

SOURCE_REPORT = "report"
SOURCE_HISTORY_BLK = "history_blk"
SOURCE_INTRADAY_LOG = "intraday_log"
SOURCE_INTRADAY_BLK = "intraday_blk"
SOURCE_PICKER_DB = "picker_db"

DEFAULT_HORIZONS = (1, 3, 5, 10)
DEFAULT_TARGET_PCT = 2.0
DEFAULT_MIN_SAMPLES = 5
DEFAULT_CALENDAR_SYMBOL = "600000"
DEFAULT_TDX_ROOT = r"D:\TradePrograms\new_tdx"

FEED_KEY = "auto_pick_feed"
FEED_LAST_KEY = "auto_pick_feed_last"
FEED_DEFAULTS = {
    "enabled": False,
    "pool": "",
    "batch": BATCH_CLOSE,
    "max_age_days": 3,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_picks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    pick_date   TEXT NOT NULL,
    code        TEXT NOT NULL,
    symbol      TEXT,
    name        TEXT,
    market      INTEGER,
    entry_price REAL,
    board       TEXT,
    trigger     TEXT,
    batch       TEXT NOT NULL,
    source      TEXT NOT NULL,
    raw_path    TEXT,
    payload     TEXT,
    imported_at TEXT,
    updated_at  TEXT,
    UNIQUE (pick_date, code, batch)
);
CREATE INDEX IF NOT EXISTS ix_stock_picks_date ON stock_picks(pick_date);
CREATE INDEX IF NOT EXISTS ix_stock_picks_batch ON stock_picks(batch, pick_date);
CREATE INDEX IF NOT EXISTS ix_stock_picks_code ON stock_picks(code);

CREATE TABLE IF NOT EXISTS stock_pick_returns (
    pick_id             INTEGER NOT NULL,
    horizon             INTEGER NOT NULL,
    entry_price         REAL,
    exit_price          REAL,
    return_pct          REAL,
    max_gain_pct        REAL,
    max_drawdown_pct    REAL,
    peak_drawdown_pct   REAL,
    bars                INTEGER,
    target_date         TEXT,
    computed_at         TEXT,
    PRIMARY KEY (pick_id, horizon)
);
CREATE INDEX IF NOT EXISTS ix_stock_pick_returns_h ON stock_pick_returns(horizon);
"""

_CODE6 = re.compile(r"^\d{6}$")
_CODE7 = re.compile(r"^([012])(\d{6})$")
_DATE8 = re.compile(r"(\d{8})")
_REPORT_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_INTRADAY_LINE = re.compile(
    r"^(\d{2}:\d{2}:\d{2})\s+([012]\d{6})\s+(\S+)\s+"
    r"([0-9]+(?:\.[0-9]+)?)\s+([+-]?[0-9]+(?:\.[0-9]+)?)%\s*(.*)$"
)


class AutoPickError(RuntimeError):
    """输入不合法或状态库不可写。"""


# ---------------------------------------------------------------- 基础工具


def now_text():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def read_text(path):
    """按 UTF-8 / GBK / GB18030 依次尝试，避免通达信导出文件乱码。"""
    raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "gbk", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def market_of(code):
    """0=深圳 1=上海 2=北京（与自动选股程序保持一致）。"""
    code = str(code or "").strip()
    if code[:2] in ("60", "68", "11", "13", "50", "51", "56", "58", "90"):
        return 1
    if code[:2] in ("43", "83", "87", "88", "92") or code[:1] in ("4", "8"):
        return 2
    return 0


def to_symbol(code):
    """6 位代码 -> SHSE.xxxxxx / SZSE.xxxxxx；北交所暂不支持返回 None。"""
    return parse_tdx_code(str(code or "").strip())


def symbol_parts(value):
    """6 位代码或 7 位市场码 -> (code, symbol)。"""
    text = str(value or "").strip()
    match = _CODE7.match(text)
    if match:
        code = match.group(2)
    elif _CODE6.match(text):
        code = text
    else:
        return None, None
    return code, to_symbol(code)


def normalize_date(value):
    text = str(value or "").strip()
    if not text:
        return ""
    text = text.replace("-", "").replace("/", "")
    return text if len(text) == 8 and text.isdigit() else ""


def _json(payload):
    return json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- TDX 数据


def resolve_tdx_root(path):
    """把 ``.../T0002/blocknew``、``.../T0002`` 或 TDX 根目录统一成根目录。"""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return ""
    root = os.path.abspath(os.path.expanduser(raw))
    if os.path.isdir(os.path.join(root, "vipdoc")):
        return root
    if os.path.isdir(os.path.join(root, "T0002", "vipdoc")):
        return root
    if os.path.basename(root).lower() == "blocknew":
        parent = os.path.dirname(root)
        if os.path.isdir(os.path.join(parent, "vipdoc")):
            return os.path.dirname(parent)
        if os.path.basename(parent).lower() == "t0002":
            candidate = os.path.dirname(parent)
            if os.path.isdir(os.path.join(candidate, "vipdoc")):
                return candidate
    return root


def tdx_day_path(root, code):
    code = str(code or "").strip()
    market = market_of(code)
    folder = "sh" if market == 1 else "bj" if market == 2 else "sz"
    return os.path.join(
        resolve_tdx_root(root), "vipdoc", folder, "lday", "%s%s.day" % (folder, code)
    )


def read_day_file(path):
    """读取通达信日线：返回 [[YYYYMMDD, open, close, high, low, vol, amount], ...]。"""
    blob = Path(path).read_bytes()
    rows = []
    for index in range(len(blob) // 32):
        day, open_, high, low, close, amount, volume, _ = struct.unpack(
            "<IIIIIfII", blob[index * 32 : (index + 1) * 32]
        )
        rows.append(
            [str(day), 0 if not open_ else open_ / 100, close / 100,
             high / 100, low / 100, volume, amount]
        )
    rows.sort(key=lambda row: row[0])
    return rows


def load_names(root):
    """读取 ``T0002/hq_cache/infoharbor_ex.code``（GBK）补全名称。"""
    path = os.path.join(resolve_tdx_root(root), "T0002", "hq_cache", "infoharbor_ex.code")
    names = {}
    if not os.path.isfile(path):
        return names
    try:
        text = Path(path).read_bytes().decode("gbk", errors="ignore")
    except OSError:
        return names
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) >= 2 and _CODE6.match(parts[0].strip()):
            names[parts[0].strip()] = parts[1].strip()
    return names


def load_calendar(root, symbol=DEFAULT_CALENDAR_SYMBOL):
    path = tdx_day_path(root, symbol)
    if not os.path.isfile(path):
        return None
    return [row[0] for row in read_day_file(path)]


# ---------------------------------------------------------------- 解析产物


def parse_report(path, names=None):
    """解析 ``报告/YYYYMMDD.md`` 的“结果”表格。"""
    path = str(path)
    text = read_text(path)
    date = ""
    for line in text.splitlines()[:5]:
        match = _REPORT_DATE.search(line)
        if match:
            date = "".join(match.groups())
            break
    if not date:
        found = _DATE8.search(os.path.basename(path))
        date = found.group(1) if found else ""

    mode = ""
    picks = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("## 结果"):
            mode = stripped.split("结果", 1)[1].strip().strip("（）()")
            continue
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 4:
            continue
        code, symbol = symbol_parts(cells[0])
        if not code:
            continue
        name = cells[1] or (names or {}).get(code, "")
        board = cells[2] if len(cells) > 2 else ""
        lu_date = normalize_date(cells[3]) if len(cells) > 3 else ""
        payload = {
            "mode": mode,
            "lu_date": lu_date,
            "pullback": cells[4] if len(cells) > 4 else "",
            "vol_ratio": cells[5] if len(cells) > 5 else "",
            "ma5": cells[6] if len(cells) > 6 else "",
        }
        trigger = "收盘选股/%s" % (mode or "未知口径")
        if lu_date:
            trigger += "（首板日 %s）" % lu_date
        picks.append(
            {
                "pick_date": date,
                "code": code,
                "symbol": symbol,
                "name": name,
                "market": market_of(code),
                "entry_price": None,
                "board": board,
                "trigger": trigger,
                "batch": BATCH_CLOSE,
                "source": SOURCE_REPORT,
                "raw_path": os.path.abspath(path),
                "payload": payload,
            }
        )
    return picks


def parse_blk(path, names=None):
    """解析 ``历史/YYYYMMDD_涨停回踩.blk`` / ``盘中信号_YYYYMMDD.blk``。"""
    path = str(path)
    base = os.path.basename(path)
    found = _DATE8.search(base)
    date = found.group(1) if found else ""
    if "盘中信号" in base:
        batch, source = BATCH_INTRADAY, SOURCE_INTRADAY_BLK
        trigger = "盘中信号/归档板块"
    else:
        batch, source = BATCH_CLOSE, SOURCE_HISTORY_BLK
        trigger = "收盘选股/归档板块"
    symbols, _ = read_blk_file(path)
    picks = []
    for symbol in symbols:
        code = str(symbol).split(".")[-1]
        picks.append(
            {
                "pick_date": date,
                "code": code,
                "symbol": symbol,
                "name": (names or {}).get(code, ""),
                "market": market_of(code),
                "entry_price": None,
                "board": "",
                "trigger": trigger,
                "batch": batch,
                "source": source,
                "raw_path": os.path.abspath(path),
                "payload": {"symbol": symbol},
            }
        )
    return picks


def parse_intraday_log(path, names=None):
    """解析 ``日志/盘中信号_YYYYMMDD.log``（含触发时间与触发价）。"""
    path = str(path)
    found = _DATE8.search(os.path.basename(path))
    date = found.group(1) if found else ""
    picks = []
    for line in read_text(path).splitlines():
        match = _INTRADAY_LINE.match(line.strip())
        if not match:
            continue
        clock, market_code, name, price, pct, rest = match.groups()
        code, symbol = symbol_parts(market_code)
        if not code:
            continue
        board_match = re.search(r"\[([^\]]+)\]", rest)
        ma = {
            "ma5": _first_float(r"MA5=([0-9.]+)", rest),
            "ma10": _first_float(r"MA10=([0-9.]+)", rest),
            "ma20": _first_float(r"MA20=([0-9.]+)", rest),
            "conv": _first_float(r"粘合=([0-9.]+)%", rest),
            "spread": _first_float(r"发散=([+-]?[0-9.]+)%", rest),
        }
        picks.append(
            {
                "pick_date": date,
                "code": code,
                "symbol": symbol,
                "name": name or (names or {}).get(code, ""),
                "market": market_of(code),
                "entry_price": float(price),
                "board": board_match.group(1).strip() if board_match else "",
                "trigger": "盘中信号/5分钟粘合发散",
                "batch": BATCH_INTRADAY,
                "source": SOURCE_INTRADAY_LOG,
                "raw_path": os.path.abspath(path),
                "payload": dict(ma, time=clock, pct=float(pct)),
            }
        )
    return picks


def _first_float(pattern, text):
    match = re.search(pattern, text or "")
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def parse_picker_db(path, include_candidates=False):
    """可选：从原程序 ``data.db`` 导入 signal（命中）与 track（候选）。"""
    path = Path(path).expanduser()
    if not path.is_file():
        raise AutoPickError("data.db 不存在: %s" % path)
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        picks = []
        if "signal" in tables:
            for row in conn.execute("SELECT * FROM signal ORDER BY date, code").fetchall():
                item = dict(row)
                code, symbol = symbol_parts(item.get("code"))
                if not code:
                    continue
                picks.append(
                    {
                        "pick_date": normalize_date(item.get("date")),
                        "code": code,
                        "symbol": symbol,
                        "name": item.get("name") or "",
                        "market": market_of(code),
                        "entry_price": _float_or_none(item.get("price")),
                        "board": item.get("board") or "",
                        "trigger": "盘中信号/关注池命中（data.db）",
                        "batch": BATCH_INTRADAY,
                        "source": SOURCE_PICKER_DB,
                        "raw_path": os.path.abspath(str(path)),
                        "payload": {
                            key: item.get(key)
                            for key in (
                                "ts", "date", "pct", "spread", "conv",
                                "ma5", "ma10", "ma20", "lu_date",
                            )
                        },
                    }
                )
        if include_candidates and "track" in tables:
            for row in conn.execute("SELECT * FROM track ORDER BY first_date, code").fetchall():
                item = dict(row)
                code, symbol = symbol_parts(item.get("code"))
                if not code:
                    continue
                picks.append(
                    {
                        "pick_date": normalize_date(item.get("first_date")),
                        "code": code,
                        "symbol": symbol,
                        "name": item.get("name") or "",
                        "market": market_of(code),
                        "entry_price": _float_or_none(item.get("entry_price")),
                        "board": item.get("board") or "",
                        "trigger": "候选池进入（data.db，非最终入选）",
                        "batch": BATCH_CANDIDATE,
                        "source": SOURCE_PICKER_DB,
                        "raw_path": os.path.abspath(str(path)),
                        "payload": {
                            key: item.get(key)
                            for key in (
                                "lu_date", "status", "hit_date", "hit_price",
                                "days_used", "ret5", "fwd1", "fwd3", "fwd5",
                                "mfe", "mae",
                            )
                        },
                    }
                )
        return picks
    finally:
        conn.close()


def _float_or_none(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def discover(picker_dir, names=None):
    """扫描原程序目录，返回 (records, artifacts)。"""
    root = Path(picker_dir).expanduser()
    if not root.is_dir():
        raise AutoPickError("选股目录不存在: %s" % root)
    records, artifacts = [], []

    reports = root / "报告"
    if reports.is_dir():
        for path in sorted(reports.glob("*.md")):
            if not _DATE8.fullmatch(path.stem):
                continue
            rows = parse_report(path, names)
            records.extend(rows)
            artifacts.append({"path": str(path), "source": SOURCE_REPORT, "rows": len(rows)})

    history = root / "历史"
    if history.is_dir():
        for path in sorted(history.glob("*.blk")):
            rows = parse_blk(path, names)
            records.extend(rows)
            artifacts.append(
                {"path": str(path), "source": rows[0]["source"] if rows else "blk", "rows": len(rows)}
            )

    logs = root / "日志"
    if logs.is_dir():
        for path in sorted(logs.glob("盘中信号_*.log")):
            rows = parse_intraday_log(path, names)
            records.extend(rows)
            artifacts.append(
                {"path": str(path), "source": SOURCE_INTRADAY_LOG, "rows": len(rows)}
            )
    return records, artifacts


# 同一 (选股日, 代码, 批次) 只保留信息更全的一份
_SOURCE_PRIORITY = {
    SOURCE_REPORT: 4,
    SOURCE_INTRADAY_LOG: 4,
    SOURCE_HISTORY_BLK: 3,
    SOURCE_INTRADAY_BLK: 2,
    SOURCE_PICKER_DB: 1,
}


def dedupe(records):
    best = {}
    for record in records:
        key = (record["pick_date"], record["code"], record["batch"])
        current = best.get(key)
        if current is None or _SOURCE_PRIORITY.get(record["source"], 0) > _SOURCE_PRIORITY.get(
            current["source"], 0
        ):
            best[key] = record
    return list(best.values())


# ---------------------------------------------------------------- 落库


def _validate(record):
    date = normalize_date(record.get("pick_date"))
    code = str(record.get("code") or "").strip()
    if not date:
        raise AutoPickError("选股日期无效: %r" % record.get("pick_date"))
    if not _CODE6.match(code):
        raise AutoPickError("股票代码无效: %r" % code)
    batch = str(record.get("batch") or "").strip()
    if batch not in BATCHES:
        raise AutoPickError("批次无效: %r" % batch)
    return date, code, batch


def import_records(conn, records, dry_run=False):
    """写入 stock_picks；同一 (日期, 代码, 批次) 幂等更新。"""
    ensure_schema(conn)
    added = updated = skipped = 0
    by_batch, by_source, warnings = {}, {}, []
    for record in records:
        try:
            date, code, batch = _validate(record)
        except AutoPickError as exc:
            warnings.append(str(exc))
            skipped += 1
            continue
        symbol = record.get("symbol") or to_symbol(code)
        market = record.get("market")
        if market is None:
            market = market_of(code)
        payload = _json(record.get("payload"))
        row = conn.execute(
            "SELECT id FROM stock_picks WHERE pick_date=? AND code=? AND batch=?",
            (date, code, batch),
        ).fetchone()
        if dry_run:
            if row is None:
                added += 1
            else:
                updated += 1
            by_batch[batch] = by_batch.get(batch, 0) + 1
            source = record.get("source") or ""
            by_source[source] = by_source.get(source, 0) + 1
            continue
        stamp = now_text()
        if row is None:
            conn.execute(
                "INSERT INTO stock_picks(pick_date, code, symbol, name, market, entry_price, "
                "board, trigger, batch, source, raw_path, payload, imported_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    date,
                    code,
                    symbol,
                    record.get("name") or None,
                    market,
                    _float_or_none(record.get("entry_price")),
                    (record.get("board") or "").strip() or None,
                    record.get("trigger") or None,
                    batch,
                    record.get("source") or "",
                    record.get("raw_path") or None,
                    payload,
                    stamp,
                    stamp,
                ),
            )
            added += 1
        else:
            conn.execute(
                "UPDATE stock_picks SET symbol=COALESCE(?, symbol), "
                "name=COALESCE(NULLIF(?,''), name), market=COALESCE(?, market), "
                "entry_price=COALESCE(?, entry_price), "
                "board=COALESCE(NULLIF(?,''), board), trigger=?, source=?, raw_path=?, "
                "payload=?, updated_at=? WHERE id=?",
                (
                    symbol,
                    record.get("name") or "",
                    market,
                    _float_or_none(record.get("entry_price")),
                    record.get("board") or "",
                    record.get("trigger") or None,
                    record.get("source") or "",
                    record.get("raw_path") or None,
                    payload,
                    stamp,
                    row["id"],
                ),
            )
            updated += 1
        by_batch[batch] = by_batch.get(batch, 0) + 1
        source = record.get("source") or ""
        by_source[source] = by_source.get(source, 0) + 1
    if not dry_run:
        conn.commit()
    return {
        "rows_added": added,
        "rows_updated": updated,
        "rows_skipped": skipped,
        "by_batch": by_batch,
        "by_source": by_source,
        "warnings": warnings[:20],
    }


def import_picker_dir(
    store,
    picker_dir,
    tdx_root=None,
    picker_db=None,
    include_candidates=False,
    dry_run=False,
):
    """导入原程序目录（报告/历史/日志）与可选 data.db。"""
    names = load_names(tdx_root) if tdx_root else {}
    records, artifacts = discover(picker_dir, names)
    if tdx_root and not names:
        artifacts.append(
            {
                "path": os.path.join(
                    resolve_tdx_root(tdx_root), "T0002", "hq_cache", "infoharbor_ex.code"
                ),
                "source": "name_cache",
                "rows": 0,
                "warning": "名称缓存不存在或为空，.blk/日志里缺名称的代码会留空",
            }
        )
    if picker_db:
        db_records = parse_picker_db(picker_db, include_candidates=include_candidates)
        records.extend(db_records)
        artifacts.append(
            {
                "path": os.path.abspath(str(picker_db)),
                "source": SOURCE_PICKER_DB,
                "rows": len(db_records),
            }
        )
    records = dedupe(records)
    result = import_records(store.conn(), records, dry_run=dry_run)
    result.update(
        {
            "status": "ok",
            "picker_dir": os.path.abspath(str(picker_dir)),
            "artifacts": artifacts,
            "records_parsed": len(records),
            "dry_run": bool(dry_run),
        }
    )
    return result


# ---------------------------------------------------------------- 前向收益


def _pick_rows(conn, batch=None, date_from=None, date_to=None, pick_id=None):
    sql = "SELECT * FROM stock_picks WHERE 1=1"
    params = []
    if pick_id is not None:
        sql += " AND id=?"
        params.append(int(pick_id))
    if batch:
        sql += " AND batch=?"
        params.append(batch)
    if date_from:
        sql += " AND pick_date>=?"
        params.append(normalize_date(date_from))
    if date_to:
        sql += " AND pick_date<=?"
        params.append(normalize_date(date_to))
    sql += " ORDER BY pick_date, code"
    return conn.execute(sql, params).fetchall()


def refresh_returns(
    store,
    tdx_root,
    horizons=DEFAULT_HORIZONS,
    batch=None,
    date_from=None,
    date_to=None,
    calendar_symbol=DEFAULT_CALENDAR_SYMBOL,
    pick_id=None,
):
    """按本地通达信日线计算 1/3/5/10 日前向收益；数据不足的 horizon 不落库。"""
    root = resolve_tdx_root(tdx_root)
    calendar = load_calendar(root, calendar_symbol)
    if not calendar:
        return {
            "status": "insufficient_data",
            "reason": "找不到交易日历 %s（TDX 根目录 %s）" % (calendar_symbol, root),
            "computed": 0,
        }
    cal_index = {date: index for index, date in enumerate(calendar)}
    horizons = sorted({int(item) for item in horizons if int(item) > 0})
    conn = store.conn()
    ensure_schema(conn)
    picks = _pick_rows(
        conn, batch=batch, date_from=date_from, date_to=date_to, pick_id=pick_id
    )
    computed = 0
    pending = 0
    missing: list[str] = []
    entry_filled = 0
    bars_cache = {}
    for pick in picks:
        code = pick["code"]
        if code not in bars_cache:
            path = tdx_day_path(root, code)
            try:
                bars_cache[code] = read_day_file(path) if os.path.isfile(path) else None
            except OSError:
                bars_cache[code] = None
        bars = bars_cache[code]
        if not bars:
            missing.append(code)
            continue
        by_date = {row[0]: row for row in bars}
        pick_date = pick["pick_date"]
        if pick_date not in cal_index or pick_date not in by_date:
            missing.append(code)
            continue
        start = cal_index[pick_date]
        entry = _float_or_none(pick["entry_price"])
        if entry is None or entry <= 0:
            entry = by_date[pick_date][2]
            if entry > 0:
                conn.execute(
                    "UPDATE stock_picks SET entry_price=?, updated_at=? WHERE id=?",
                    (entry, now_text(), pick["id"]),
                )
                entry_filled += 1
        if entry is None or entry <= 0:
            missing.append(code)
            continue
        for horizon in horizons:
            target_index = start + horizon
            if target_index >= len(calendar):
                pending += 1
                continue
            target_date = calendar[target_index]
            target_bar = by_date.get(target_date)
            if not target_bar:
                pending += 1
                continue
            window = [
                row
                for date, row in by_date.items()
                if pick_date < date <= target_date
            ]
            if not window:
                pending += 1
                continue
            window.sort(key=lambda row: row[0])
            high = max(row[3] for row in window)
            low = min(row[4] for row in window)
            peak = entry
            peak_drawdown = 0.0
            for row in window:
                peak = max(peak, row[3])
                if peak > 0:
                    peak_drawdown = min(peak_drawdown, row[4] / peak - 1)
            conn.execute(
                "INSERT INTO stock_pick_returns(pick_id, horizon, entry_price, exit_price, "
                "return_pct, max_gain_pct, max_drawdown_pct, peak_drawdown_pct, bars, "
                "target_date, computed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(pick_id, horizon) DO UPDATE SET "
                "entry_price=excluded.entry_price, exit_price=excluded.exit_price, "
                "return_pct=excluded.return_pct, max_gain_pct=excluded.max_gain_pct, "
                "max_drawdown_pct=excluded.max_drawdown_pct, "
                "peak_drawdown_pct=excluded.peak_drawdown_pct, bars=excluded.bars, "
                "target_date=excluded.target_date, computed_at=excluded.computed_at",
                (
                    pick["id"],
                    horizon,
                    round(entry, 4),
                    round(target_bar[2], 4),
                    round((target_bar[2] / entry - 1) * 100, 4),
                    round((high / entry - 1) * 100, 4),
                    round(min(0.0, (low / entry - 1) * 100), 4),
                    round(min(0.0, peak_drawdown * 100), 4),
                    len(window),
                    target_date,
                    now_text(),
                ),
            )
            computed += 1
    conn.commit()
    return {
        "status": "ok" if computed else "insufficient_data",
        "computed": computed,
        "picks": len(picks),
        "entry_filled": entry_filled,
        "pending": pending,
        "missing_symbols": sorted(set(missing))[:20],
        "reason": "没有可计算的完整窗口" if not computed else "",
    }


# ---------------------------------------------------------------- 统计


def _normalize_horizons(values):
    if not values:
        return list(DEFAULT_HORIZONS)
    return sorted({int(item) for item in values if int(item) > 0})


def _percentile(values, ratio):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _summarize(rows, horizon, target_pct, min_samples):
    subset = [row for row in rows if row["horizon"] == horizon]
    n = len(subset)
    if n < min_samples:
        return {
            "status": "insufficient_data",
            "n": n,
            "reason": "样本 %d < 最少 %d" % (n, min_samples),
        }
    returns = [row["return_pct"] for row in subset]
    hits = [row for row in subset if row["max_gain_pct"] >= target_pct]
    return {
        "status": "ok",
        "n": n,
        "avg_return_pct": round(sum(returns) / n, 2),
        "median_return_pct": round(_percentile(returns, 0.5), 2),
        "win_rate_pct": round(sum(1 for value in returns if value > 0) / n * 100, 1),
        "hit_rate_pct": round(len(hits) / n * 100, 1),
        "avg_max_gain_pct": round(sum(row["max_gain_pct"] for row in subset) / n, 2),
        "avg_max_drawdown_pct": round(
            sum(row["max_drawdown_pct"] for row in subset) / n, 2
        ),
        "avg_peak_drawdown_pct": round(
            sum(row["peak_drawdown_pct"] for row in subset) / n, 2
        ),
        "best_return_pct": round(max(returns), 2),
        "worst_return_pct": round(min(returns), 2),
    }


def _group_key(pick, group_by):
    if group_by == "batch":
        return pick["batch"]
    if group_by == "month":
        return pick["pick_date"][:6]
    if group_by == "source":
        return pick["source"]
    if group_by == "date":
        return pick["pick_date"]
    return ""


def pick_stats(
    db_path,
    batch=None,
    date_from=None,
    date_to=None,
    horizons=None,
    target_pct=DEFAULT_TARGET_PCT,
    min_samples=DEFAULT_MIN_SAMPLES,
    group_by=None,
):
    """读取已落库的前向收益做统计；样本不足时只报 n，不算均值。"""
    from readside.db import DatabaseUnavailable, connect_ro, table_exists

    path = Path(db_path).expanduser()
    if not path.is_file():
        raise AutoPickError("状态库不存在: %s" % path)
    try:
        conn = connect_ro(path)
    except DatabaseUnavailable as exc:
        raise AutoPickError(str(exc))
    try:
        if not table_exists(conn, "stock_picks"):
            return {
                "status": "insufficient_data",
                "reason": "还没有 stock_picks 表：先运行 pick_stats.py import",
                "total_picks": 0,
            }
        sql = "SELECT * FROM stock_picks WHERE 1=1"
        params = []
        if batch:
            sql += " AND batch=?"
            params.append(batch)
        if date_from:
            sql += " AND pick_date>=?"
            params.append(normalize_date(date_from))
        if date_to:
            sql += " AND pick_date<=?"
            params.append(normalize_date(date_to))
        picks = [dict(row) for row in conn.execute(sql + " ORDER BY pick_date, code", params)]
        if not picks:
            return {
                "status": "insufficient_data",
                "reason": "筛选范围内没有选股记录",
                "total_picks": 0,
            }
        horizons = _normalize_horizons(horizons)
        catalog = {
            "total_picks": len(picks),
            "by_batch": _counts(picks, "batch"),
            "by_source": _counts(picks, "source"),
            "first_date": min(pick["pick_date"] for pick in picks),
            "last_date": max(pick["pick_date"] for pick in picks),
            "with_entry_price": sum(1 for pick in picks if pick["entry_price"]),
        }
        if not table_exists(conn, "stock_pick_returns"):
            return {
                "status": "insufficient_data",
                "reason": "还没有前向收益：先运行 pick_stats.py refresh",
                "total_picks": len(picks),
                "catalog": catalog,
            }
        ids = [pick["id"] for pick in picks]
        returns = []
        # 候选池批次可能上千条，分块查询避免 SQLite 变量上限
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            returns.extend(
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM stock_pick_returns WHERE pick_id IN (%s)" % marks,
                    chunk,
                )
            )
        if not returns:
            return {
                "status": "insufficient_data",
                "reason": "还没有可用的前向收益：先运行 pick_stats.py refresh",
                "total_picks": len(picks),
                "catalog": catalog,
            }
        by_id = {pick["id"]: pick for pick in picks}
        merged = []
        for row in returns:
            pick = by_id.get(row["pick_id"])
            if not pick:
                continue
            item = dict(pick)
            item.update(row)
            merged.append(item)

        result = {
            "status": "ok",
            "scope": {
                "batch": batch,
                "date_from": normalize_date(date_from) or None,
                "date_to": normalize_date(date_to) or None,
                "horizons": horizons,
                "target_pct": target_pct,
                "min_samples": min_samples,
            },
            "catalog": catalog,
            "horizons": {
                str(horizon): _summarize(merged, horizon, target_pct, min_samples)
                for horizon in horizons
            },
            "warnings": [],
        }
        if batch == BATCH_CANDIDATE or any(pick["batch"] == BATCH_CANDIDATE for pick in picks):
            result["warnings"].append(
                "candidate 批次是原程序候选池跟踪记录，不是最终入选；与 close/intraday 不可混算"
            )
        if group_by:
            groups = {}
            for row in merged:
                key = _group_key(row, group_by)
                groups.setdefault(key, []).append(row)
            result["groups"] = {
                key: {
                    "n_picks": len({row["pick_id"] for row in rows}),
                    "horizons": {
                        str(horizon): _summarize(rows, horizon, target_pct, min_samples)
                        for horizon in horizons
                    },
                }
                for key, rows in sorted(groups.items())
            }
        if all(
            item.get("status") != "ok" for item in result["horizons"].values()
        ):
            result["status"] = "insufficient_data"
            result["reason"] = "所有周期的有效样本都少于 %d，暂不下结论" % min_samples
        return result
    finally:
        conn.close()


def _counts(rows, field):
    counts = {}
    for row in rows:
        key = str(row.get(field) or "")
        counts[key] = counts.get(key, 0) + 1
    return counts


# ---------------------------------------------------------------- 自动进池开关


def _read_meta_ro(db_path, key):
    """只读读取 meta；表不存在返回 None。"""
    path = Path(db_path).expanduser()
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=? LIMIT 1", (key,)
        ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row[0])
        except (TypeError, ValueError):
            return None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def get_feed_config(db_path):
    """读取开关；任何缺失/损坏都按“关闭”处理。"""
    value = _read_meta_ro(db_path, FEED_KEY)
    config = dict(FEED_DEFAULTS)
    if isinstance(value, dict):
        config.update(value)
    config["enabled"] = bool(config.get("enabled"))
    config["pool"] = str(config.get("pool") or "").strip()
    config["batch"] = str(config.get("batch") or BATCH_CLOSE).strip()
    try:
        config["max_age_days"] = int(config.get("max_age_days", 3))
    except (TypeError, ValueError):
        config["max_age_days"] = 3
    return config


def set_feed_config(store, enabled, pool=None, batch=None, max_age_days=None):
    """写入开关配置；enable 时必须指定已存在的池。"""
    current = get_feed_config(store.path)
    if pool is not None:
        current["pool"] = str(pool).strip()
    if batch is not None:
        current["batch"] = str(batch).strip()
    if max_age_days is not None:
        current["max_age_days"] = int(max_age_days)
    current["enabled"] = bool(enabled)
    if current["enabled"]:
        if current["batch"] not in BATCHES:
            raise AutoPickError("批次无效: %s" % current["batch"])
        current["pool"] = pool_ops.clean_pool_name(current.get("pool"))
        names = {row["pool_name"] for row in store.load_pools()}
        if current["pool"] not in names:
            raise AutoPickError(
                "池 %s 不在参数表里；请先在控制台或 pool_cli.py 建池" % current["pool"]
            )
    current["updated_at"] = now_text()
    store.set_meta(FEED_KEY, current)
    return current


def feed_apply(store, tdx_root=None, pick_date=None, dry_run=False):
    """把最近一批选股投递到目标池（策略执行，不直接写表/板块）。"""
    config = get_feed_config(store.path)
    if not config["enabled"]:
        return {"status": "disabled", "message": "自动进池开关未开启，未做任何投递"}
    batch = config["batch"]
    conn = store.conn()
    ensure_schema(conn)
    if pick_date:
        pick_date = normalize_date(pick_date)
    else:
        row = conn.execute(
            "SELECT MAX(pick_date) AS d FROM stock_picks WHERE batch=?", (batch,)
        ).fetchone()
        pick_date = row["d"] if row else ""
    if not pick_date:
        return {"status": "no_picks", "message": "没有可投递的选股记录", "batch": batch}

    wanted = [
        row
        for row in conn.execute(
            "SELECT code, pick_date FROM stock_picks WHERE batch=? AND pick_date=? "
            "ORDER BY code",
            (batch, pick_date),
        ).fetchall()
    ]
    symbols = []
    skipped = []
    for row in wanted:
        symbol = to_symbol(row["code"])
        if symbol:
            symbols.append(symbol)
        else:
            skipped.append(row["code"])
    if not symbols:
        return {
            "status": "no_symbols",
            "message": "这一批没有可投递的深沪代码（北交所暂不支持）",
            "batch": batch,
            "pick_date": pick_date,
        }

    age, reason = _pick_age(tdx_root, pick_date)
    limit = config["max_age_days"]
    if age is not None and age > limit:
        return {
            "status": "stale",
            "message": "选股日 %s 已过 %d（%s），超过 max_age_days=%d，未投递"
            % (pick_date, age, reason, limit),
            "batch": batch,
            "pick_date": pick_date,
            "age_days": age,
            "reason": reason,
        }

    request = {
        "ts": time.time(),
        "action": "add",
        "pool": config["pool"],
        "symbols": sorted(set(symbols)),
        "source": "auto_picks",
    }
    pool_ops.validate_request(request)
    result = {
        "status": "submitted",
        "dry_run": bool(dry_run),
        "pool": config["pool"],
        "batch": batch,
        "pick_date": pick_date,
        "symbols": request["symbols"],
        "skipped_codes": skipped,
        "age_days": age,
        "message": "已投递 meta.pool_request；策略运行中约 3 秒内执行",
    }
    if dry_run:
        return result
    store.set_meta(pool_ops.REQUEST_KEY, request)
    store.set_meta(
        FEED_LAST_KEY,
        {
            "ts": request["ts"],
            "at": now_text(),
            "pool": config["pool"],
            "batch": batch,
            "pick_date": pick_date,
            "symbols": request["symbols"],
        },
    )
    return result


def _pick_age(tdx_root, pick_date):
    """选股日距最新交易日的交易日数；无日线时退回自然日差。"""
    if tdx_root:
        calendar = load_calendar(resolve_tdx_root(tdx_root))
        if calendar:
            if pick_date in calendar:
                return len(calendar) - 1 - calendar.index(pick_date), "交易日"
            return None, "选股日不在交易日历里"
    try:
        then = dt.datetime.strptime(pick_date, "%Y%m%d").date()
        return (dt.date.today() - then).days, "自然日（无日线数据）"
    except ValueError:
        return None, "选股日无法解析"
