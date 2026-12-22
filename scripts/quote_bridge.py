#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金字塔实时行情 → 「市场温度」快照发布器（侧车通道的发布端）。

它只做**管道**：把上游拿到的一次行情归一成 :data:`readside.quote_source.SCHEMA` 约定的
快照，原子写到 ``run/quote_snapshot.json``（可选再写一份 ``run/quote.sqlite``）。
Web 进程只读这份快照，不 import 金字塔库、不新增服务。

因为金字塔的 Python API 符号尚未确认（见 ``docs/integration/pyramid-realtime.md`` §3），
本脚本**不猜任何 API**：上游数据由 ``--input`` 提供。取数的那 3~8 行留在
``scripts/quote_sidecar.py`` 的 ``fetch_quotes()`` 里，等 v2 探测结果确认后再填。

用法::

    :: 1) 自检：不需要金字塔，验证发布/读取链路
    python scripts\\quote_bridge.py selftest

    :: 2) 发布一份已经拿到手的行情（JSON 或 CSV）
    python scripts\\quote_bridge.py publish --input quotes.json
    python scripts\\quote_bridge.py publish --input quotes.csv --sqlite

    :: 3) 带上成分股名单（默认自动读 config/breadth_constituents.json）
    python scripts\\quote_bridge.py publish --input quotes.json --members config\\breadth_constituents.json

输入 JSON 最小形状（``quotes`` 也可以是 ``{"sh000300": {...}}`` 这种字典）::

    {"source": "pyramid:python", "quote_ts": "2026-12-22 14:31:03",
     "quotes": [{"code": "000300", "market": "sh", "name": "沪深300",
                 "last": 3980.12, "prev_close": 3950.0, "pct": 0.76}],
     "members": [{"index_code": "000300", "member_code": "600000", "market": "sh"}]}

CSV 需要表头，列名至少包含 ``code``，其余按 ``code,market,name,last,prev_close,pct``
可选；缺 ``pct`` 时用 ``last/prev_close`` 折算。

退出码：0 成功；1 输入不合法/没有可用行情；2 参数或路径问题。
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

SCHEMA = "juejintdx.quote/1"
ROOT_DIR = Path(__file__).resolve().parents[1]

DEFAULT_OUT_DIR = "run"
JSON_NAME = "quote_snapshot.json"
SQLITE_NAME = "quote.sqlite"
MEMBERS_NAME = os.path.join("config", "breadth_constituents.json")

MAX_QUOTES = 20000
MAX_MEMBERS = 20000
MARKET_CODE = {"sh": "1", "sz": "0", "bj": "2"}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _tz():
    return dt.timezone(dt.timedelta(hours=8))


def _now():
    return dt.datetime.now(_tz())


def _fmt(value):
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _code7(code, market=None):
    text = str(code or "").strip().strip('"')
    if len(text) == 7 and text[0] in "012" and text[1:].isdigit():
        return text
    if len(text) != 6 or not text.isdigit():
        return ""
    prefix = MARKET_CODE.get(str(market or "").strip().lower())
    if prefix is None:
        prefix = "1" if text[0] == "6" else "0"
    return prefix + text


def _market_name(code7):
    return {"1": "sh", "0": "sz", "2": "bj"}.get(code7[:1], "sh")


def _parse_ts(value):
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed = dt.datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
        else:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_tz())
    return parsed


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(str(tmp), str(path))


# ---------------------------------------------------------------------------
# 输入
# ---------------------------------------------------------------------------


def read_input(path, fmt="auto"):
    """读输入文件 → 原始 dict；CSV 会转成 ``{"quotes": [...]}``。"""
    target = Path(path)
    if not target.is_file():
        raise ValueError("输入文件不存在：%s" % target)
    suffix = target.suffix.lower()
    if fmt == "auto":
        fmt = "csv" if suffix == ".csv" else "json"
    if fmt == "csv":
        rows = []
        with open(str(target), "r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                if not row:
                    continue
                clean = {(key or "").strip().lower(): (value or "").strip() for key, value in row.items()}
                if clean.get("code"):
                    rows.append(clean)
        return {"quotes": rows}
    with open(str(target), "r", encoding="utf-8-sig") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("JSON 顶层必须是对象")
    return payload


def _iter_quotes(payload):
    quotes = payload.get("quotes")
    if isinstance(quotes, dict):
        for key, item in quotes.items():
            if isinstance(item, dict):
                merged = dict(item)
                merged.setdefault("code", key)
                yield merged
        return
    for item in quotes or []:
        yield item


def _read_members_file(path):
    """``{"000300": ["1600000", ...]}`` 或 ``[{index_code, member_code, market}]``。"""
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    out = []
    if isinstance(data, dict):
        for index_code, members in data.items():
            if not isinstance(members, list):
                continue
            for member in members:
                out.append({"index_code": str(index_code), "member_code": member})
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                out.append(item)
    return out


def _next_seq(path):
    try:
        with open(str(path), "r", encoding="utf-8-sig") as handle:
            previous = json.load(handle)
        return int(previous.get("seq") or 0) + 1
    except (OSError, ValueError, TypeError):
        return 1


#: 发布端统计字段：用来区分「没行情」与「代码没归一」，页面上两者含义完全不同
STAT_KEYS = (
    "quotes",
    "index_quotes",
    "members",
    "unique_members",
    "member_quotes",
    "no_quote_members",
    "unit_dropped_members",
    "unparsed_members",
)


def _stats_of(raw):
    out = {}
    if isinstance(raw, dict):
        for key in STAT_KEYS:
            try:
                out[key] = int(raw.get(key) or 0)
            except (TypeError, ValueError):
                out[key] = 0
    return out


def _session_state(clock):
    if clock.weekday() >= 5:
        return "closed"
    minutes = clock.hour * 60 + clock.minute
    if minutes < 9 * 60 + 30:
        return "pre_open"
    if minutes < 11 * 60 + 30:
        return "trading"
    if minutes < 13 * 60:
        return "lunch"
    if minutes < 15 * 60:
        return "trading"
    return "closed"


# ---------------------------------------------------------------------------
# 归一
# ---------------------------------------------------------------------------


def normalize(payload, now=None, seq=1, source=None, session_state=None, members_extra=None):
    """把任意来源的一次行情收敛成标准快照；返回 ``(snapshot, report)``。"""
    clock = now or _now()
    quotes = {}
    dropped = 0
    for raw in _iter_quotes(payload):
        if len(quotes) >= MAX_QUOTES:
            break
        if not isinstance(raw, dict):
            dropped += 1
            continue
        key = _code7(raw.get("code") or raw.get("symbol"), raw.get("market"))
        if not key:
            dropped += 1
            continue
        last = _num(raw.get("last") or raw.get("price") or raw.get("close"))
        prev = _num(raw.get("prev_close") or raw.get("pre_close") or raw.get("yclose"))
        pct = _num(raw.get("pct") or raw.get("change_pct") or raw.get("pct_chg"))
        if pct is None and last is not None and prev:
            pct = (last / prev - 1.0) * 100.0
        if pct is not None and not (-100.0 <= pct <= 100.0):
            dropped += 1
            continue
        if last is not None and last <= 0:
            last = None
        quotes[key] = {
            "code": key,
            "market": str(raw.get("market") or _market_name(key)).lower(),
            "name": str(raw.get("name") or "")[:32],
            "last": last,
            "prev_close": prev,
            "pct": round(pct, 4) if pct is not None else None,
            "volume": _num(raw.get("volume")),
            "amount": _num(raw.get("amount")),
            "ts": str(raw.get("ts") or "")[:32],
        }

    members = {}
    candidates = list(payload.get("members") or []) + list(members_extra or [])
    for raw in candidates:
        if not isinstance(raw, dict):
            continue
        index_code = str(raw.get("index_code") or raw.get("index") or "").strip()
        if len(index_code) == 7:
            index_code = index_code[1:]
        if len(index_code) != 6 or not index_code.isdigit():
            continue
        key = _code7(raw.get("member_code") or raw.get("code"), raw.get("market"))
        if not key:
            continue
        bucket = members.setdefault(index_code, [])
        if key not in bucket and len(bucket) < MAX_MEMBERS:
            bucket.append(key)

    quote_ts = _parse_ts(payload.get("quote_ts"))
    if quote_ts is None:
        stamps = [_parse_ts(item.get("ts")) for item in quotes.values()]
        stamps = [item for item in stamps if item is not None]
        quote_ts = max(stamps) if stamps else clock

    snapshot = {
        "schema": SCHEMA,
        "source": str(source or payload.get("source") or "quote_bridge")[:64],
        "published_at": _fmt(clock),
        "quote_ts": _fmt(quote_ts),
        "session_state": str(session_state or payload.get("session_state") or _session_state(clock))[:16],
        "seq": int(seq),
        "warnings": [str(item)[:200] for item in (payload.get("warnings") or [])][:20],
        "stats": _stats_of(payload.get("stats")),
        "quotes": [quotes[key] for key in sorted(quotes)],
        "members": [
            {"index_code": index_code, "member_code": member, "market": _market_name(member)}
            for index_code in sorted(members)
            for member in sorted(members[index_code])
        ],
    }
    report = {
        "quotes": len(snapshot["quotes"]),
        "members": len(snapshot["members"]),
        "index_codes": sorted({item["code"][1:] for item in snapshot["quotes"]} & {"000016", "000300", "000688", "000905", "399006", "399330"}),
        "dropped": dropped,
        "quote_ts": snapshot["quote_ts"],
        "seq": snapshot["seq"],
    }
    return snapshot, report


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------


def write_json(snapshot, directory=None):
    target = Path(directory or (ROOT_DIR / DEFAULT_OUT_DIR)) / JSON_NAME
    _atomic_write(target, json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return target


SQLITE_DDL = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)",
    "CREATE TABLE IF NOT EXISTS quotes (code TEXT PRIMARY KEY, market TEXT, name TEXT,"
    " last REAL, prev_close REAL, pct REAL, volume REAL, amount REAL, ts TEXT)",
    "CREATE TABLE IF NOT EXISTS members (index_code TEXT, member_code TEXT, market TEXT,"
    " PRIMARY KEY (index_code, member_code))",
)


def write_sqlite(snapshot, directory=None):
    target = Path(directory or (ROOT_DIR / DEFAULT_OUT_DIR)) / SQLITE_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=5.0)
    try:
        # 不用 WAL：读端是只读连接，DELETE 模式不需要 -wal/-shm 也能读到最新一版
        conn.execute("PRAGMA journal_mode=DELETE")
        for ddl in SQLITE_DDL:
            conn.execute(ddl)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM meta")
        conn.execute("DELETE FROM quotes")
        conn.execute("DELETE FROM members")
        meta = {
            "schema": snapshot["schema"],
            "source": snapshot["source"],
            "published_at": snapshot["published_at"],
            "quote_ts": snapshot["quote_ts"],
            "session_state": snapshot["session_state"],
            "seq": str(snapshot["seq"]),
            "warnings": json.dumps(snapshot.get("warnings") or [], ensure_ascii=False),
            "stats": json.dumps(snapshot.get("stats") or {}, ensure_ascii=False),
        }
        conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", sorted(meta.items()))
        conn.executemany(
            "INSERT INTO quotes (code, market, name, last, prev_close, pct, volume, amount, ts)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (item["code"], item["market"], item["name"], item["last"], item["prev_close"],
                 item["pct"], item["volume"], item["amount"], item["ts"])
                for item in snapshot["quotes"]
            ],
        )
        conn.executemany(
            "INSERT INTO members (index_code, member_code, market) VALUES (?, ?, ?)",
            [(item["index_code"], item["member_code"], item["market"]) for item in snapshot["members"]],
        )
        conn.commit()
    finally:
        conn.close()
    return target


def _load_consumer():
    """按文件路径加载消费端，绕开 readside 包的重量级 __init__。"""
    path = ROOT_DIR / "readside" / "quote_source.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("quote_source_standalone", str(path))
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------


def cmd_publish(args):
    members_extra = []
    members_path = args.members
    if members_path is None:
        default_members = ROOT_DIR / MEMBERS_NAME
        if default_members.is_file():
            members_path = str(default_members)
    if members_path:
        try:
            members_extra = _read_members_file(members_path)
        except (OSError, ValueError) as exc:
            print("[错误] 成分股名单读取失败：%s" % exc, file=sys.stderr)
            return 1

    try:
        payload = read_input(args.input, args.format)
    except (OSError, ValueError) as exc:
        print("[错误] 输入解析失败：%s" % exc, file=sys.stderr)
        return 1

    out_dir = Path(args.out or (ROOT_DIR / DEFAULT_OUT_DIR))
    seq = _next_seq(out_dir / JSON_NAME)
    snapshot, report = normalize(
        payload,
        seq=seq,
        source=args.source,
        session_state=args.session_state,
        members_extra=members_extra,
    )
    if not snapshot["quotes"]:
        print("[错误] 没有可用行情（检查 code 是否为 6 位数字、pct 是否在 ±100 内）", file=sys.stderr)
        return 1

    json_path = write_json(snapshot, out_dir)
    sqlite_path = write_sqlite(snapshot, out_dir) if args.sqlite else None
    result = {
        "status": "ok",
        "json": str(json_path),
        "sqlite": str(sqlite_path) if sqlite_path else None,
        "members_source": members_path,
        "report": report,
    }
    if args.verify:
        consumer = _load_consumer()
        if consumer is not None:
            loaded = consumer.load(path=json_path)
            result["verify"] = {
                "state": loaded["state"],
                "age_seconds": loaded["age_seconds"],
                "quotes": loaded["stats"]["quotes"],
                "members": loaded["stats"]["members"],
                "indices": loaded["stats"]["indices"],
                "reason": loaded["reason"],
            }
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def cmd_selftest(args):
    """不需要金字塔：造一份 6 指数 + 3 只成分股的快照，写盘再读回。"""
    clock = _now()
    quotes = []
    for code, market, name, pct in (
        ("000016", "sh", "上证50", -1.83),
        ("000300", "sh", "沪深300", -1.21),
        ("000688", "sh", "科创50", -2.65),
        ("000905", "sh", "中证500", -1.02),
        ("399006", "sz", "创业板指", 0.42),
        ("399330", "sz", "深证100", 0.18),
    ):
        quotes.append({"code": code, "market": market, "name": name, "last": 1000.0, "prev_close": 1000.0,
                       "pct": pct, "ts": _fmt(clock)})
    quotes.extend(
        [
            {"code": "600000", "market": "sh", "name": "浦发银行", "last": 10.0, "prev_close": 10.2, "pct": -1.96},
            {"code": "600519", "market": "sh", "name": "贵州茅台", "last": 1500.0, "prev_close": 1520.0, "pct": -1.32},
            {"code": "000001", "market": "sz", "name": "平安银行", "last": 11.0, "prev_close": 10.9, "pct": 0.92},
        ]
    )
    members = [{"index_code": "000300", "member_code": "600000"}, {"index_code": "000300", "member_code": "600519"},
               {"index_code": "000300", "member_code": "000001"}]
    snapshot, report = normalize(
        {"source": "selftest", "quote_ts": _fmt(clock), "quotes": quotes, "members": members},
        seq=1,
    )
    out_dir = Path(args.out or (ROOT_DIR / DEFAULT_OUT_DIR))
    json_path = write_json(snapshot, out_dir)
    sqlite_path = write_sqlite(snapshot, out_dir)

    result = {"status": "ok", "json": str(json_path), "sqlite": str(sqlite_path), "report": report, "reads": {}}
    consumer = _load_consumer()
    if consumer is None:
        result["status"] = "partial"
        result["message"] = "未找到 readside/quote_source.py，跳过读回校验"
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 1
    for label, target in (("json", json_path), ("sqlite", sqlite_path)):
        loaded = consumer.load(path=target)
        result["reads"][label] = {
            "state": loaded["state"],
            "age_seconds": loaded["age_seconds"],
            "quotes": loaded["stats"]["quotes"],
            "members": loaded["stats"]["members"],
            "indices": loaded["stats"]["indices"],
            "index_pct_000300": (loaded["index_pcts"].get("000300") or {}).get("pct"),
            "reason": loaded["reason"],
        }
    ok = all(item["state"] == "fresh" and item["quotes"] >= 9 for item in result["reads"].values())
    result["status"] = "ok" if ok else "failed"
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if ok else 1


def build_parser():
    parser = argparse.ArgumentParser(
        description="金字塔行情 → 市场温度快照发布器（不改金字塔策略、不在交易路径上）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    publish = sub.add_parser("publish", help="把一次行情归一成快照并落盘")
    publish.add_argument("--input", required=True, help="上游行情文件（JSON 或 CSV）")
    publish.add_argument("--format", default="auto", choices=("auto", "json", "csv"), help="输入格式")
    publish.add_argument("--out", default=None, help="输出目录，默认 <仓库>/run")
    publish.add_argument("--members", default=None, help="成分股名单，默认 config/breadth_constituents.json")
    publish.add_argument("--source", default=None, help="数据源标识，默认取输入里的 source")
    publish.add_argument("--session-state", default=None, help="覆盖时段标注（trading/lunch/closed）")
    publish.add_argument("--sqlite", action="store_true", help="同时写 run/quote.sqlite")
    publish.add_argument("--verify", action="store_true", help="写完后用消费端读回校验")
    publish.set_defaults(func=cmd_publish)

    selftest = sub.add_parser("selftest", help="不需要金字塔的端到端自检")
    selftest.add_argument("--out", default=None, help="输出目录，默认 <仓库>/run")
    selftest.set_defaults(func=cmd_selftest)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
