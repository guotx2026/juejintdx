# -*- coding: utf-8 -*-
"""自动选股接入：五级漏斗 + ZTHC 旧链路 + 盘中信号 → 记录、收益、统计、可选进池。

两条链路严格分开
    * ``funnel``：选股工作台五级漏斗（RMBK 热门板块指数 / HXCB 候选 / HLCH 回落 /
      SLCH 缩量 / GZCH 关注）。四个个股池是**累计口径**，同一只票只存“当天最深一层”，
      需要浅层名单时按 ``level_rank >= N`` 反推。
    * ``zthc``：旧 ``run_daily.py`` 的盘后选股（报告/历史 ``*_涨停回踩.blk``），独立批次，
      不与漏斗混算。
    * ``intraday``：盘中信号（日志 / 工作台 ``signal(s)`` 表），独立批次。

设计边界
    * 只读原程序产物，不改它的代码、运行方式、输出路径与计划任务。
    * 读 ``.blk``/``.ebk`` 只解析文本；进池走 ``meta.pool_request``，由策略执行并回写 .blk。
    * ``meta.auto_pick_feed`` 不存在或 ``enabled=false`` 时只落库，绝不投递。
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
from tdx_blocks import parse_tdx_code

CHAIN_FUNNEL = "funnel"
CHAIN_ZTHC = "zthc"
CHAIN_INTRADAY = "intraday"
BATCHES = (CHAIN_FUNNEL, CHAIN_ZTHC, CHAIN_INTRADAY)

LEVELS = ("candidate", "pullback", "shrink", "focus")
LEVEL_RANK = {name: index for index, name in enumerate(LEVELS)}
LEVEL_LABEL = {
    "candidate": "候选池(HXCB)",
    "pullback": "回落池(HLCH)",
    "shrink": "缩量池(SLCH)",
    "focus": "关注池(GZCH)",
}
BLOCK_LEVELS = (
    ("HXCB", "candidate"),
    ("HLCH", "pullback"),
    ("SLCH", "shrink"),
    ("GZCH", "focus"),
)
EBK_LEVELS = {
    "2_候选池": "candidate",
    "3_回落池": "pullback",
    "4_缩量池": "shrink",
    "5_关注池": "focus",
}

SOURCE_REPORT = "report"
SOURCE_HISTORY_BLK = "history_blk"
SOURCE_INTRADAY_LOG = "intraday_log"
SOURCE_INTRADAY_BLK = "intraday_blk"
SOURCE_WORKBENCH_DB = "workbench_db"
SOURCE_BLOCKNEW = "blocknew_blk"
SOURCE_EBK = "ebk"

DEFAULT_HORIZONS = (1, 3, 5, 10)
DEFAULT_TARGET_PCT = 2.0
DEFAULT_MIN_SAMPLES = 5
DEFAULT_MIN_DAYS = 5
DEFAULT_CALENDAR_SYMBOL = "600000"
DEFAULT_TDX_ROOT = r"D:\TradePrograms\new_tdx"
DEFAULT_BLOCKNEW_DIR = r"D:\TradePrograms\new_tdx\T0002\blocknew"

# 工作台 db.DEFAULTS 的默认值；param 表只覆盖其中一部分
WORKBENCH_DEFAULTS = {
    "win": 10.0,
    "vol_avg": 0.85,
    "vol_last": 0.60,
    "max_days": 5.0,
    "top_n": 5.0,
    "near_pct": 1.5,
    "board_filter": 0.0,
    "ex_trail": 5.0,
    "ex_start": 3.0,
    "ex_back": 1.5,
}

FEED_KEY = "auto_pick_feed"
FEED_LAST_KEY = "auto_pick_feed_last"
FEED_SOURCES = {"focus": LEVEL_RANK["focus"], "shrink": LEVEL_RANK["shrink"]}
FEED_DEFAULTS = {
    "enabled": False,
    "pool": "",
    "source": "focus",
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
    level       TEXT,
    level_rank  INTEGER,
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

CREATE TABLE IF NOT EXISTS funnel_snapshots (
    snapshot_date TEXT PRIMARY KEY,
    candidate     INTEGER NOT NULL DEFAULT 0,
    pullback      INTEGER NOT NULL DEFAULT 0,
    shrink        INTEGER NOT NULL DEFAULT 0,
    focus         INTEGER NOT NULL DEFAULT 0,
    sources       TEXT,
    raw_path      TEXT,
    imported_at   TEXT
);

CREATE TABLE IF NOT EXISTS board_snapshots (
    snapshot_date TEXT NOT NULL,
    board_code    TEXT NOT NULL,
    board_name    TEXT,
    source        TEXT,
    raw_path      TEXT,
    imported_at   TEXT,
    PRIMARY KEY (snapshot_date, board_code)
);

CREATE TABLE IF NOT EXISTS pick_params (
    snapshot_date TEXT NOT NULL,
    key           TEXT NOT NULL,
    value         REAL,
    source        TEXT,
    raw_path      TEXT,
    imported_at   TEXT,
    PRIMARY KEY (snapshot_date, key)
);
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
    cols = {row[1] for row in conn.execute("PRAGMA table_info(stock_picks)")}
    if "level" not in cols:
        conn.execute("ALTER TABLE stock_picks ADD COLUMN level TEXT")
    if "level_rank" not in cols:
        conn.execute("ALTER TABLE stock_picks ADD COLUMN level_rank INTEGER")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_stock_picks_level "
        "ON stock_picks(batch, level_rank, pick_date)"
    )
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
    """0=深圳 1=上海 2=北京（按用户确认的市场码规则）。"""
    code = str(code or "").strip()
    if code[:2] in ("60", "68", "11", "13", "50", "51", "56", "58", "90"):
        return 1
    if code[:2] in ("43", "83", "87", "88", "92"):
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


def date_from_mtime(path):
    try:
        return dt.datetime.fromtimestamp(Path(path).stat().st_mtime).strftime("%Y%m%d")
    except OSError:
        return ""


def _json(payload):
    return json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)


def _float_or_none(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _counts(rows, field):
    counts = {}
    for row in rows:
        key = str(row.get(field) if row.get(field) is not None else "")
        counts[key] = counts.get(key, 0) + 1
    return counts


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


def load_board_names(root):
    """读取 ``tdxzs3.cfg``（GBK）的 881xxx 板块名称。"""
    path = os.path.join(resolve_tdx_root(root), "T0002", "hq_cache", "tdxzs3.cfg")
    names = {}
    if not os.path.isfile(path):
        return names
    try:
        text = Path(path).read_bytes().decode("gbk", errors="ignore")
    except OSError:
        return names
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) >= 6 and parts[1].startswith("881"):
            names[parts[1].strip()] = parts[0].strip()
    return names


def load_calendar(root, symbol=DEFAULT_CALENDAR_SYMBOL):
    path = tdx_day_path(root, symbol)
    if not os.path.isfile(path):
        return None
    return [row[0] for row in read_day_file(path)]


def _load_lc5_last_date(path):
    """只读 .lc5 最后一根 K 线日期，用于诊断。"""
    try:
        blob = Path(path).read_bytes()
        if len(blob) < 32:
            return ""
        date_code, _time, *_ = struct.unpack("<HHfffffii", blob[-32:])
        year = date_code // 2048 + 2004
        month = (date_code % 2048) // 100
        day = (date_code % 2048) % 100
        return "%04d%02d%02d" % (year, month, day)
    except (OSError, struct.error):
        return ""


# ---------------------------------------------------------------- 通用解析


def parse_tdx_lines(path):
    """解析 .blk/.ebk 文本行，返回 [(market, code)]；支持 0/1/2 前缀与 6 位代码。"""
    text = read_text(path)
    out, seen = [], set()
    for line in text.splitlines():
        item = line.strip().lstrip("\ufeff")
        if not item or item.startswith("#") or item.startswith("1|0|0|"):
            continue
        item = item.split()[0].strip('",;')
        match = _CODE7.match(item)
        if match:
            market, code = int(match.group(1)), match.group(2)
        elif _CODE6.match(item):
            code = item
            market = market_of(code)
        else:
            continue
        key = (market, code)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def parse_report(path, names=None):
    """解析旧链路 ``报告/YYYYMMDD.md`` 的“结果”表格（batch=zthc）。"""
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
        trigger = "ZTHC/%s" % (mode or "未知口径")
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
                "batch": CHAIN_ZTHC,
                "level": None,
                "level_rank": None,
                "source": SOURCE_REPORT,
                "raw_path": os.path.abspath(path),
                "payload": payload,
            }
        )
    return picks


def parse_history_blk(path, names=None):
    """解析旧链路 ``历史/YYYYMMDD_涨停回踩.blk``（batch=zthc）。"""
    path = str(path)
    found = _DATE8.search(os.path.basename(path))
    date = found.group(1) if found else ""
    intraday = "盘中信号" in os.path.basename(path)
    picks = []
    for market, code in parse_tdx_lines(path):
        picks.append(
            {
                "pick_date": date,
                "code": code,
                "symbol": to_symbol(code),
                "name": (names or {}).get(code, ""),
                "market": market,
                "entry_price": None,
                "board": "",
                "trigger": "盘中信号/归档板块" if intraday else "ZTHC/归档板块",
                "batch": CHAIN_INTRADAY if intraday else CHAIN_ZTHC,
                "level": "focus" if intraday else None,
                "level_rank": LEVEL_RANK["focus"] if intraday else None,
                "source": SOURCE_INTRADAY_BLK if intraday else SOURCE_HISTORY_BLK,
                "raw_path": os.path.abspath(path),
                "payload": {"market": market},
            }
        )
    return picks


def parse_intraday_log(path, names=None):
    """解析 ``日志/盘中信号_YYYYMMDD.log``（batch=intraday，level=focus）。"""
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
        payload = {
            "time": clock,
            "pct": float(pct),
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
                "batch": CHAIN_INTRADAY,
                "level": "focus",
                "level_rank": LEVEL_RANK["focus"],
                "source": SOURCE_INTRADAY_LOG,
                "raw_path": os.path.abspath(path),
                "payload": payload,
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


def discover_zthc(picker_dir, names=None):
    """扫描旧链路报告、历史 .blk、盘中信号日志。"""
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
            artifacts.append({"path": str(path), "source": SOURCE_REPORT, "batch": CHAIN_ZTHC, "rows": len(rows)})
    history = root / "历史"
    if history.is_dir():
        for path in sorted(history.glob("*.blk")):
            rows = parse_history_blk(path, names)
            records.extend(rows)
            artifacts.append(
                {
                    "path": str(path),
                    "source": rows[0]["source"] if rows else SOURCE_HISTORY_BLK,
                    "batch": rows[0]["batch"] if rows else CHAIN_ZTHC,
                    "rows": len(rows),
                }
            )
    logs = root / "日志"
    if logs.is_dir():
        for path in sorted(logs.glob("盘中信号_*.log")):
            rows = parse_intraday_log(path, names)
            records.extend(rows)
            artifacts.append(
                {"path": str(path), "source": SOURCE_INTRADAY_LOG, "batch": CHAIN_INTRADAY, "rows": len(rows)}
            )
    return records, artifacts


# ---------------------------------------------------------------- 工作台 data.db


def read_workbench_db(path, names=None, board_names=None, date=None):
    """读取工作台 ``signals/signal`` 与 ``param``；只读，不写 data.db。"""
    db_path = Path(path).expanduser()
    if not db_path.is_file():
        raise AutoPickError("工作台 data.db 不存在: %s" % db_path)
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        signal_table = "signals" if "signals" in tables else "signal" if "signal" in tables else ""
        records = []
        name_map = dict(names or {})
        board_map = dict(board_names or {})
        dates = []
        if signal_table:
            for row in conn.execute("SELECT * FROM %s ORDER BY date, code" % signal_table).fetchall():
                item = dict(row)
                code, symbol = symbol_parts(item.get("code"))
                if not code:
                    continue
                pick_date = normalize_date(item.get("date"))
                if not pick_date:
                    continue
                dates.append(pick_date)
                name = item.get("name") or ""
                board = item.get("board") or ""
                if name:
                    name_map[code] = name
                if board:
                    board_map[code] = board
                records.append(
                    {
                        "pick_date": pick_date,
                        "code": code,
                        "symbol": symbol,
                        "name": name or name_map.get(code, ""),
                        "market": market_of(code),
                        "entry_price": _float_or_none(item.get("price")),
                        "board": board,
                        "trigger": "盘中信号/关注池命中（data.db）",
                        "batch": CHAIN_INTRADAY,
                        "level": "focus",
                        "level_rank": LEVEL_RANK["focus"],
                        "source": SOURCE_WORKBENCH_DB,
                        "raw_path": os.path.abspath(str(db_path)),
                        "payload": {
                            key: item.get(key)
                            for key in ("ts", "date", "pct", "spread", "conv", "ma5", "ma10", "ma20", "lu_date")
                        },
                    }
                )

        params = {}
        if "param" in tables:
            for row in conn.execute("SELECT key, value FROM param").fetchall():
                try:
                    params[str(row["key"])] = float(row["value"])
                except (TypeError, ValueError):
                    continue
        snapshot_date = normalize_date(date) or (max(dates) if dates else date_from_mtime(db_path))
        param_rows = []
        for key, default in WORKBENCH_DEFAULTS.items():
            if key in params:
                param_rows.append((key, params[key], "param"))
            else:
                param_rows.append((key, default, "default"))
        for key, value in params.items():
            if key not in WORKBENCH_DEFAULTS:
                param_rows.append((key, value, "param"))
        return {
            "records": records,
            "params": param_rows,
            "param_date": snapshot_date,
            "names": name_map,
            "boards": board_map,
            "artifacts": [
                {
                    "path": str(db_path),
                    "source": SOURCE_WORKBENCH_DB,
                    "batch": CHAIN_INTRADAY,
                    "rows": len(records),
                    "table": signal_table or None,
                }
            ],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- 五级漏斗


def _merge_level(bucket, code, market, level, source, path):
    rank = LEVEL_RANK[level]
    item = bucket.get(code)
    if item is None:
        bucket[code] = {
            "code": code,
            "market": market,
            "level": level,
            "level_rank": rank,
            "deepest_source": source,
            "deepest_path": str(path),
            "sources": [{"source": source, "path": str(path), "level": level}],
        }
        return
    item["sources"].append({"source": source, "path": str(path), "level": level})
    if rank > item["level_rank"]:
        item["level"] = level
        item["level_rank"] = rank
        item["deepest_source"] = source
        item["deepest_path"] = str(path)


def parse_funnel_sources(blocknew_dir=None, ebk_dir=None, date=None, names=None, board_names=None):
    """解析五个 blk + 选股输出 ebk，合并成“每票一层”的累计漏斗快照。"""
    names = dict(names or {})
    board_names = dict(board_names or {})
    warnings = []
    candidates = []  # (path, level|None, source, kind)
    if blocknew_dir:
        base = Path(blocknew_dir).expanduser()
        if base.is_dir():
            for block, level in BLOCK_LEVELS:
                path = base / ("%s.blk" % block)
                if path.is_file():
                    candidates.append((path, level, SOURCE_BLOCKNEW, "stock"))
                else:
                    warnings.append("缺少 %s.blk（%s）" % (block, base))
            rmbk = base / "RMBK.blk"
            if rmbk.is_file():
                candidates.append((rmbk, None, SOURCE_BLOCKNEW, "board"))
            else:
                warnings.append("缺少 RMBK.blk（%s）" % base)
        else:
            candidates.append((base, None, SOURCE_BLOCKNEW, "missing_dir"))
    if ebk_dir:
        base = Path(ebk_dir).expanduser()
        if base.is_dir():
            for stem, level in EBK_LEVELS.items():
                path = base / (stem + ".ebk")
                if path.is_file():
                    candidates.append((path, level, SOURCE_EBK, "stock"))
                else:
                    warnings.append("缺少 %s.ebk（%s）" % (stem, base))
            hot = base / "1_热门板块.ebk"
            if hot.is_file():
                candidates.append((hot, None, SOURCE_EBK, "board"))
            else:
                warnings.append("缺少 1_热门板块.ebk（%s）" % base)
        else:
            candidates.append((base, None, SOURCE_EBK, "missing_dir"))

    artifacts = []
    existing = [c for c in candidates if c[3] != "missing_dir" and c[0].is_file()]
    for path, _, source, kind in candidates:
        if kind == "missing_dir":
            warnings.append("%s 目录不存在: %s" % (source, path))
    if not existing:
        return {
            "date": normalize_date(date),
            "records": [],
            "boards": [],
            "snapshot": None,
            "artifacts": artifacts,
            "warnings": warnings,
        }

    file_dates = {}
    for path, _, _, _ in existing:
        file_dates[str(path)] = date_from_mtime(path)
    if date:
        chosen_date = normalize_date(date)
    else:
        dates = [value for value in file_dates.values() if value]
        chosen_date = max(dates) if dates else dt.date.today().strftime("%Y%m%d")
        for path, level, source, kind in existing:
            if file_dates.get(str(path)) and file_dates[str(path)] != chosen_date:
                warnings.append(
                    "%s 的日期是 %s，与快照日 %s 不一致，已跳过"
                    % (os.path.basename(str(path)), file_dates[str(path)], chosen_date)
                )
        existing = [
            item for item in existing
            if not file_dates.get(str(item[0])) or file_dates[str(item[0])] == chosen_date
        ]

    bucket = {}
    boards = {}
    row_counts = {}
    stock_files = 0
    for path, level, source, kind in existing:
        try:
            rows = parse_tdx_lines(path)
        except OSError as exc:
            warnings.append("读取失败 %s: %s" % (path, exc))
            continue
        row_counts[str(path)] = len(rows)
        artifacts.append(
            {
                "path": str(path),
                "source": source,
                "kind": kind,
                "level": level,
                "rows": len(rows),
            }
        )
        if kind == "board":
            for market, code in rows:
                if code.startswith("881"):
                    boards[code] = {
                        "board_code": code,
                        "board_name": board_names.get(code, ""),
                        "source": source,
                        "raw_path": str(path),
                    }
            continue
        stock_files += 1
        for market, code in rows:
            _merge_level(bucket, code, market, level, source, path)

    records = []
    for code, item in sorted(bucket.items()):
        rank = item["level_rank"]
        record = {
            "pick_date": chosen_date,
            "code": code,
            "symbol": to_symbol(code),
            "name": names.get(code, ""),
            "market": item["market"],
            "entry_price": None,
            "board": "",
            "trigger": "漏斗/%s" % LEVEL_LABEL[item["level"]],
            "batch": CHAIN_FUNNEL,
            "level": item["level"],
            "level_rank": rank,
            "source": item["deepest_source"],
            "raw_path": item["deepest_path"],
            "payload": {
                "levels": list(LEVELS[: rank + 1]),
                "sources": item["sources"],
            },
        }
        records.append(record)

    snapshot = None
    if stock_files:
        counts = {
            level: sum(1 for record in records if record["level_rank"] >= LEVEL_RANK[level])
            for level in LEVELS
        }
        snapshot = {
            "snapshot_date": chosen_date,
            "candidate": counts["candidate"],
            "pullback": counts["pullback"],
            "shrink": counts["shrink"],
            "focus": counts["focus"],
            "sources": _json(
                [
                    {"source": source, "path": str(path), "rows": row_counts.get(str(path), 0)}
                    for path, _, source, kind in existing
                    if kind == "stock"
                ]
            ),
            "raw_path": str(blocknew_dir or ebk_dir or ""),
        }
    elif existing:
        warnings.append("没有找到任何个股层文件（HXCB/HLCH/SLCH/GZCH 或 2~5 号 ebk）")

    return {
        "date": chosen_date,
        "records": records,
        "boards": list(boards.values()),
        "snapshot": snapshot,
        "artifacts": artifacts,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 落库


_SOURCE_PRIORITY = {
    SOURCE_REPORT: 5,
    SOURCE_INTRADAY_LOG: 5,
    SOURCE_BLOCKNEW: 4,
    SOURCE_HISTORY_BLK: 3,
    SOURCE_EBK: 3,
    SOURCE_INTRADAY_BLK: 2,
    SOURCE_WORKBENCH_DB: 2,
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
    level = record.get("level")
    rank = record.get("level_rank")
    if batch == CHAIN_FUNNEL:
        if level not in LEVEL_RANK:
            raise AutoPickError("漏斗层级无效: %r" % level)
        rank = LEVEL_RANK[level]
    elif level in LEVEL_RANK:
        rank = LEVEL_RANK[level]
    else:
        level, rank = None, None
    return date, code, batch, level, rank


def import_records(conn, records, dry_run=False):
    """写入 stock_picks；同一 (日期, 代码, 批次) 幂等，层级只升不降。"""
    ensure_schema(conn)
    added = updated = skipped = 0
    by_batch, by_level, by_source, warnings = {}, {}, {}, []
    for record in records:
        try:
            date, code, batch, level, rank = _validate(record)
        except AutoPickError as exc:
            warnings.append(str(exc))
            skipped += 1
            continue
        row = conn.execute(
            "SELECT id, level, level_rank, source, raw_path, payload FROM stock_picks "
            "WHERE pick_date=? AND code=? AND batch=?",
            (date, code, batch),
        ).fetchone()
        symbol = record.get("symbol") or to_symbol(code)
        market = record.get("market")
        if market is None:
            market = market_of(code)
        payload = _json(record.get("payload"))
        if dry_run:
            added += 1 if row is None else 0
            updated += 0 if row is None else 1
        elif row is None:
            stamp = now_text()
            conn.execute(
                "INSERT INTO stock_picks(pick_date, code, symbol, name, market, entry_price, "
                "board, trigger, batch, level, level_rank, source, raw_path, payload, "
                "imported_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    date, code, symbol, record.get("name") or None, market,
                    _float_or_none(record.get("entry_price")),
                    (record.get("board") or "").strip() or None,
                    record.get("trigger") or None, batch, level, rank,
                    record.get("source") or "", record.get("raw_path") or None,
                    payload, stamp, stamp,
                ),
            )
            added += 1
        else:
            old_rank = row["level_rank"]
            if rank is not None and (old_rank is None or rank > old_rank):
                new_level, new_rank = level, rank
                effective_source = record.get("source") or ""
                effective_path = record.get("raw_path") or None
                effective_payload = payload
            else:
                new_level, new_rank = row["level"], old_rank
                effective_source = row["source"]
                effective_path = row["raw_path"]
                effective_payload = row["payload"]
            conn.execute(
                "UPDATE stock_picks SET symbol=COALESCE(?, symbol), "
                "name=COALESCE(NULLIF(?,''), name), market=COALESCE(?, market), "
                "entry_price=COALESCE(?, entry_price), "
                "board=COALESCE(NULLIF(?,''), board), trigger=?, level=?, level_rank=?, "
                "source=?, raw_path=?, payload=?, updated_at=? WHERE id=?",
                (
                    symbol, record.get("name") or "", market,
                    _float_or_none(record.get("entry_price")),
                    record.get("board") or "", record.get("trigger") or None,
                    new_level, new_rank, effective_source,
                    effective_path, effective_payload, now_text(), row["id"],
                ),
            )
            updated += 1
        by_batch[batch] = by_batch.get(batch, 0) + 1
        by_level[str(level or "")] = by_level.get(str(level or ""), 0) + 1
        source = record.get("source") or ""
        by_source[source] = by_source.get(source, 0) + 1
    if not dry_run:
        conn.commit()
    return {
        "rows_added": added,
        "rows_updated": updated,
        "rows_skipped": skipped,
        "by_batch": by_batch,
        "by_level": by_level,
        "by_source": by_source,
        "warnings": warnings[:20],
    }


def upsert_funnel_snapshot(conn, snapshot):
    if not snapshot:
        return False
    conn.execute(
        "INSERT INTO funnel_snapshots(snapshot_date, candidate, pullback, shrink, focus, "
        "sources, raw_path, imported_at) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(snapshot_date) DO UPDATE SET candidate=excluded.candidate, "
        "pullback=excluded.pullback, shrink=excluded.shrink, focus=excluded.focus, "
        "sources=excluded.sources, raw_path=excluded.raw_path, "
        "imported_at=excluded.imported_at",
        (
            snapshot["snapshot_date"], snapshot["candidate"], snapshot["pullback"],
            snapshot["shrink"], snapshot["focus"], snapshot.get("sources"),
            snapshot.get("raw_path"), now_text(),
        ),
    )
    conn.commit()
    return True


def upsert_boards(conn, boards, snapshot_date):
    if not boards:
        return 0
    for board in boards:
        conn.execute(
            "INSERT INTO board_snapshots(snapshot_date, board_code, board_name, source, "
            "raw_path, imported_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(snapshot_date, board_code) DO UPDATE SET "
            "board_name=COALESCE(NULLIF(excluded.board_name,''), board_snapshots.board_name), "
            "source=excluded.source, raw_path=excluded.raw_path, imported_at=excluded.imported_at",
            (
                snapshot_date, board["board_code"], board.get("board_name") or "",
                board.get("source") or "", board.get("raw_path") or "", now_text(),
            ),
        )
    conn.commit()
    return len(boards)


def upsert_params(conn, snapshot_date, params, raw_path):
    if not params:
        return 0
    for key, value, source in params:
        conn.execute(
            "INSERT INTO pick_params(snapshot_date, key, value, source, raw_path, imported_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(snapshot_date, key) DO UPDATE SET "
            "value=excluded.value, source=excluded.source, raw_path=excluded.raw_path, "
            "imported_at=excluded.imported_at",
            (snapshot_date, key, value, source, raw_path, now_text()),
        )
    conn.commit()
    return len(params)


def import_all(
    store,
    picker_dir=None,
    blocknew_dir=None,
    ebk_dir=None,
    picker_db=None,
    tdx_root=None,
    date=None,
    dry_run=False,
):
    """导入五级漏斗、ZTHC 旧链路、盘中信号与工作台参数；幂等。"""
    names = load_names(tdx_root) if tdx_root else {}
    boards = load_board_names(tdx_root) if tdx_root else {}
    artifacts, warnings, records = [], [], []

    workbench = None
    if picker_db:
        workbench = read_workbench_db(picker_db, names=names, board_names=boards, date=date)
        records.extend(workbench["records"])
        artifacts.extend(workbench["artifacts"])
        names.update(workbench["names"])
        boards.update(workbench["boards"])

    if picker_dir:
        z_records, z_artifacts = discover_zthc(picker_dir, names)
        records.extend(z_records)
        artifacts.extend(z_artifacts)

    funnel = parse_funnel_sources(
        blocknew_dir=blocknew_dir,
        ebk_dir=ebk_dir,
        date=date,
        names=names,
        board_names=boards,
    )
    records.extend(funnel["records"])
    artifacts.extend(funnel["artifacts"])
    warnings.extend(funnel["warnings"])

    if tdx_root and not names:
        warnings.append("未读取到通达信名称缓存，.blk/ebk 里缺名称的代码会留空")

    records = dedupe(records)
    result = import_records(store.conn(), records, dry_run=dry_run)
    result.update(
        {
            "status": "ok",
            "picker_dir": os.path.abspath(str(picker_dir)) if picker_dir else None,
            "blocknew_dir": os.path.abspath(str(blocknew_dir)) if blocknew_dir else None,
            "ebk_dir": os.path.abspath(str(ebk_dir)) if ebk_dir else None,
            "records_parsed": len(records),
            "artifacts": artifacts,
            "dry_run": bool(dry_run),
            "funnel_date": funnel.get("date"),
            "warnings": (result.get("warnings") or []) + warnings,
        }
    )
    if not dry_run:
        if funnel.get("snapshot"):
            result["funnel_snapshot_saved"] = upsert_funnel_snapshot(
                store.conn(), funnel["snapshot"]
            )
            result["funnel_snapshot"] = funnel["snapshot"]
        if funnel.get("boards"):
            result["boards_saved"] = upsert_boards(
                store.conn(), funnel["boards"], funnel["date"]
            )
        if workbench:
            result["params_saved"] = upsert_params(
                store.conn(), workbench["param_date"], workbench["params"],
                os.path.abspath(str(picker_db)),
            )
            result["param_date"] = workbench["param_date"]
    return result


# ---------------------------------------------------------------- 前向收益


def _pick_rows(conn, batch=None, level=None, date_from=None, date_to=None, pick_id=None):
    sql = "SELECT * FROM stock_picks WHERE 1=1"
    params = []
    if pick_id is not None:
        sql += " AND id=?"
        params.append(int(pick_id))
    if batch:
        sql += " AND batch=?"
        params.append(batch)
    if level:
        sql += " AND level=?"
        params.append(level)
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
    level=None,
    date_from=None,
    date_to=None,
    calendar_symbol=DEFAULT_CALENDAR_SYMBOL,
    pick_id=None,
):
    """按本地通达信日线计算 1/3/5/10 日前向收益。"""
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
    picks = _pick_rows(conn, batch=batch, level=level, date_from=date_from, date_to=date_to, pick_id=pick_id)
    computed = pending = entry_filled = 0
    missing = []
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
                row for date, row in by_date.items() if pick_date < date <= target_date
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
                    pick["id"], horizon, round(entry, 4), round(target_bar[2], 4),
                    round((target_bar[2] / entry - 1) * 100, 4),
                    round((high / entry - 1) * 100, 4),
                    round(min(0.0, (low / entry - 1) * 100), 4),
                    round(min(0.0, peak_drawdown * 100), 4),
                    len(window), target_date, now_text(),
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
        "avg_max_drawdown_pct": round(sum(row["max_drawdown_pct"] for row in subset) / n, 2),
        "avg_peak_drawdown_pct": round(sum(row["peak_drawdown_pct"] for row in subset) / n, 2),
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
    if group_by == "level":
        return pick["level"] or "-"
    return ""


def _ratio_pct(numerator, denominator):
    if not denominator:
        return None
    return round(numerator / denominator * 100, 1)


def funnel_stats(db_path, date_from=None, date_to=None, min_days=DEFAULT_MIN_DAYS):
    """每日五级数量与转化率；少于 min_days 个活跃日只报数量、不下结论。"""
    from readside.db import DatabaseUnavailable, connect_ro, table_exists

    path = Path(db_path).expanduser()
    if not path.is_file():
        raise AutoPickError("状态库不存在: %s" % path)
    try:
        conn = connect_ro(path)
    except DatabaseUnavailable as exc:
        raise AutoPickError(str(exc))
    try:
        if not table_exists(conn, "funnel_snapshots"):
            return {
                "status": "insufficient_data",
                "reason": "还没有漏斗快照：先运行 pick_stats.py import",
                "days": 0,
            }
        sql = "SELECT * FROM funnel_snapshots WHERE 1=1"
        params = []
        if date_from:
            sql += " AND snapshot_date>=?"
            params.append(normalize_date(date_from))
        if date_to:
            sql += " AND snapshot_date<=?"
            params.append(normalize_date(date_to))
        rows = [dict(row) for row in conn.execute(sql + " ORDER BY snapshot_date", params)]
        if not rows:
            return {
                "status": "insufficient_data",
                "reason": "筛选范围内没有漏斗快照",
                "days": 0,
            }
        daily = [
            {
                "date": row["snapshot_date"],
                "candidate": int(row["candidate"] or 0),
                "pullback": int(row["pullback"] or 0),
                "shrink": int(row["shrink"] or 0),
                "focus": int(row["focus"] or 0),
            }
            for row in rows
        ]
        counts = {
            level: sum(item[level] for item in daily)
            for level in LEVELS
        }
        active_days = sum(1 for item in daily if item["candidate"] > 0)
        result = {
            "status": "ok",
            "days": len(daily),
            "active_days": active_days,
            "counts": counts,
            "daily": daily,
            "conversion": {},
            "by_month": {},
            "warnings": [],
        }
        if active_days < min_days:
            result["status"] = "insufficient_data"
            result["reason"] = "有候选的交易日 %d < 最少 %d，转化率暂不下结论" % (
                active_days, min_days
            )
        else:
            result["conversion"] = {
                "candidate_to_pullback_pct": _ratio_pct(counts["pullback"], counts["candidate"]),
                "pullback_to_shrink_pct": _ratio_pct(counts["shrink"], counts["pullback"]),
                "shrink_to_focus_pct": _ratio_pct(counts["focus"], counts["shrink"]),
                "candidate_to_focus_pct": _ratio_pct(counts["focus"], counts["candidate"]),
            }
            daily_rates = []
            for item in daily:
                if item["candidate"] <= 0:
                    continue
                daily_rates.append(
                    {
                        "candidate_to_pullback_pct": _ratio_pct(item["pullback"], item["candidate"]),
                        "pullback_to_shrink_pct": _ratio_pct(item["shrink"], item["pullback"]),
                        "shrink_to_focus_pct": _ratio_pct(item["focus"], item["shrink"]),
                        "candidate_to_focus_pct": _ratio_pct(item["focus"], item["candidate"]),
                    }
                )
            if daily_rates:
                result["conversion"]["avg_daily"] = {
                    key: round(
                        sum(rate[key] for rate in daily_rates if rate[key] is not None)
                        / max(1, sum(1 for rate in daily_rates if rate[key] is not None)),
                        1,
                    )
                    for key in daily_rates[0]
                }
        months = {}
        for item in daily:
            months.setdefault(item["date"][:6], []).append(item)
        for month, items in sorted(months.items()):
            month_counts = {level: sum(item[level] for item in items) for level in LEVELS}
            month_active = sum(1 for item in items if item["candidate"] > 0)
            payload = {
                "days": len(items),
                "active_days": month_active,
                "counts": month_counts,
                "status": "ok" if month_active >= min_days else "insufficient_data",
            }
            if month_active >= min_days:
                payload["conversion"] = {
                    "candidate_to_pullback_pct": _ratio_pct(
                        month_counts["pullback"], month_counts["candidate"]
                    ),
                    "pullback_to_shrink_pct": _ratio_pct(
                        month_counts["shrink"], month_counts["pullback"]
                    ),
                    "shrink_to_focus_pct": _ratio_pct(
                        month_counts["focus"], month_counts["shrink"]
                    ),
                    "candidate_to_focus_pct": _ratio_pct(
                        month_counts["focus"], month_counts["candidate"]
                    ),
                }
            result["by_month"][month] = payload
        return result
    finally:
        conn.close()


def pick_stats(
    db_path,
    batch=None,
    level=None,
    date_from=None,
    date_to=None,
    horizons=None,
    target_pct=DEFAULT_TARGET_PCT,
    min_samples=DEFAULT_MIN_SAMPLES,
    min_days=DEFAULT_MIN_DAYS,
    group_by=None,
):
    """收益统计 + 漏斗转化率；样本不足时明确返回 insufficient_data。"""
    from readside.db import DatabaseUnavailable, connect_ro, table_exists

    path = Path(db_path).expanduser()
    if not path.is_file():
        raise AutoPickError("状态库不存在: %s" % path)
    try:
        conn = connect_ro(path)
    except DatabaseUnavailable as exc:
        raise AutoPickError(str(exc))
    try:
        horizons = _normalize_horizons(horizons)
        result = {
            "status": "insufficient_data",
            "scope": {
                "batch": batch,
                "level": level,
                "date_from": normalize_date(date_from) or None,
                "date_to": normalize_date(date_to) or None,
                "horizons": horizons,
                "target_pct": target_pct,
                "min_samples": min_samples,
                "min_days": min_days,
            },
            "catalog": {},
            "horizons": {
                str(horizon): {"status": "insufficient_data", "n": 0, "reason": "没有选股记录"}
                for horizon in horizons
            },
            "warnings": [],
        }
        picks = []
        if table_exists(conn, "stock_picks"):
            sql = "SELECT * FROM stock_picks WHERE 1=1"
            params = []
            if batch:
                sql += " AND batch=?"
                params.append(batch)
            if level:
                sql += " AND level=?"
                params.append(level)
            if date_from:
                sql += " AND pick_date>=?"
                params.append(normalize_date(date_from))
            if date_to:
                sql += " AND pick_date<=?"
                params.append(normalize_date(date_to))
            picks = [dict(row) for row in conn.execute(sql + " ORDER BY pick_date, code", params)]
        result["catalog"] = {
            "total_picks": len(picks),
            "by_batch": _counts(picks, "batch"),
            "by_level": _counts(picks, "level"),
            "by_source": _counts(picks, "source"),
            "first_date": min((pick["pick_date"] for pick in picks), default=None),
            "last_date": max((pick["pick_date"] for pick in picks), default=None),
            "with_entry_price": sum(1 for pick in picks if pick["entry_price"]),
        }

        returns = []
        if picks and table_exists(conn, "stock_pick_returns"):
            ids = [pick["id"] for pick in picks]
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
        by_id = {pick["id"]: pick for pick in picks}
        merged = []
        for row in returns:
            pick = by_id.get(row["pick_id"])
            if not pick:
                continue
            item = dict(pick)
            item.update(row)
            merged.append(item)

        if merged:
            result["horizons"] = {
                str(horizon): _summarize(merged, horizon, target_pct, min_samples)
                for horizon in horizons
            }
            result["returns_status"] = (
                "ok"
                if any(item.get("status") == "ok" for item in result["horizons"].values())
                else "insufficient_data"
            )
            if group_by:
                groups = {}
                for row in merged:
                    groups.setdefault(_group_key(row, group_by), []).append(row)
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
        else:
            result["returns_status"] = "insufficient_data"
            result["returns_reason"] = (
                "没有选股记录" if not picks else "还没有可用的前向收益：先运行 pick_stats.py refresh"
            )
            result["horizons"] = {
                str(horizon): {
                    "status": "insufficient_data",
                    "n": 0,
                    "reason": result["returns_reason"],
                }
                for horizon in horizons
            }

        result["funnel"] = None
        if batch in (None, CHAIN_FUNNEL):
            result["funnel"] = funnel_stats(
                db_path, date_from=date_from, date_to=date_to, min_days=min_days
            )

        returns_ok = result.get("returns_status") == "ok"
        funnel_ok = bool(result.get("funnel") and result["funnel"].get("status") == "ok")
        if returns_ok or funnel_ok:
            result["status"] = "ok"
        else:
            result["status"] = "insufficient_data"
            reasons = []
            if not returns_ok and result.get("returns_reason"):
                reasons.append(result["returns_reason"])
            if result.get("funnel") and result["funnel"].get("reason"):
                reasons.append("漏斗：" + result["funnel"]["reason"])
            result["reason"] = "；".join(reasons) or "数据不足"
        if batch == CHAIN_FUNNEL and not any(
            pick["level_rank"] is not None for pick in picks
        ) and picks:
            result["warnings"].append("funnel 批次缺少层级字段，请重新导入")
        return result
    finally:
        conn.close()


# ---------------------------------------------------------------- 自动进池开关


def _read_meta_ro(db_path, key):
    path = Path(db_path).expanduser()
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=? LIMIT 1", (key,)).fetchone()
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
    config["source"] = str(config.get("source") or "focus").strip()
    if config["source"] not in FEED_SOURCES:
        config["source"] = "focus"
    try:
        config["max_age_days"] = int(config.get("max_age_days", 3))
    except (TypeError, ValueError):
        config["max_age_days"] = 3
    return config


def set_feed_config(store, enabled, pool=None, source=None, max_age_days=None):
    """写入开关配置；enable 时必须指定已存在的池。"""
    current = get_feed_config(store.path)
    if pool is not None:
        current["pool"] = str(pool).strip()
    if source is not None:
        current["source"] = str(source).strip()
    if max_age_days is not None:
        current["max_age_days"] = int(max_age_days)
    current["enabled"] = bool(enabled)
    if current["enabled"]:
        if current["source"] not in FEED_SOURCES:
            raise AutoPickError("进池来源只能是 focus 或 shrink: %s" % current["source"])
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
    """把对应漏斗层最新一批代码投递到目标池（策略执行，不直接写 .blk）。"""
    config = get_feed_config(store.path)
    if not config["enabled"]:
        return {"status": "disabled", "message": "自动进池开关未开启，未做任何投递"}
    source = config["source"]
    target_rank = FEED_SOURCES[source]
    conn = store.conn()
    ensure_schema(conn)
    if pick_date:
        pick_date = normalize_date(pick_date)
    else:
        row = conn.execute("SELECT MAX(snapshot_date) AS d FROM funnel_snapshots").fetchone()
        pick_date = (row["d"] if row else "") or ""
        if not pick_date:
            row = conn.execute(
                "SELECT MAX(pick_date) AS d FROM stock_picks WHERE batch=?", (CHAIN_FUNNEL,)
            ).fetchone()
            pick_date = row["d"] if row else ""
    if not pick_date:
        return {
            "status": "no_picks",
            "message": "没有可投递的漏斗记录",
            "source": source,
        }
    wanted = [
        row
        for row in conn.execute(
            "SELECT code, level, level_rank FROM stock_picks "
            "WHERE batch=? AND pick_date=? AND level_rank>=? ORDER BY code",
            (CHAIN_FUNNEL, pick_date, target_rank),
        ).fetchall()
    ]
    symbols, skipped = [], []
    if not wanted:
        return {
            "status": "no_picks",
            "message": "最新快照日 %s 的 %s 层为 0，不回退旧日期"
            % (pick_date, source),
            "source": source,
            "pick_date": pick_date,
        }
    for row in wanted:
        symbol = to_symbol(row["code"])
        if symbol:
            symbols.append(symbol)
        else:
            skipped.append(row["code"])
    if not symbols:
        return {
            "status": "no_symbols",
            "message": "这一层没有可投递的深沪代码（北交所暂不支持）",
            "source": source,
            "pick_date": pick_date,
        }
    age, reason = _pick_age(tdx_root, pick_date)
    if age is not None and age > config["max_age_days"]:
        return {
            "status": "stale",
            "message": "漏斗快照日 %s 已过 %d（%s），超过 max_age_days=%d，未投递"
            % (pick_date, age, reason, config["max_age_days"]),
            "source": source,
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
        "source": source,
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
            "source": source,
            "pick_date": pick_date,
            "symbols": request["symbols"],
        },
    )
    return result


def _pick_age(tdx_root, pick_date):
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
