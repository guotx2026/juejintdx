# -*- coding: utf-8 -*-
"""金字塔实时行情快照的**只读**消费层（市场温度专用）。

边界（与 ``docs/integration/pyramid-realtime.md`` 对齐）：

* 只读：本模块只打开发布端写好的 JSON / SQLite，**不写**任何文件，也不碰 ``trader_state.db``；
* 不 import 金字塔任何库：快照是普通文件，Web 进程只做解析与判活；
* 只服务「市场温度」：``main.py`` / ``console.py`` 的交易路径不引用本模块；
* 不新增服务：没有常驻线程、没有端口，采集仍由 Web 现有的后台循环驱动。

发布端（金字塔侧的侧车）写的是 :data:`SCHEMA` 约定的一份快照，字段见
``docs/integration/pyramid-realtime.md`` §4。消费端在这里做三件事：

1. **校验**（schema / 必填字段 / 数值范围），坏数据一律降级，不半信半疑地用；
2. **判活**（``published_at`` / ``quote_ts`` 距今超过 ``max_age`` 即 ``stale``）；
3. **归一**（把 6 位代码 + 市场换算成 ``breadth`` 内部用的 7 位「市场码+代码」）。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Optional

SCHEMA = "juejintdx.quote/1"
JSON_FILENAME = "quote_snapshot.json"
SQLITE_FILENAME = "quote.sqlite"

ENV_QUOTE = "BREADTH_QUOTE"
ENV_MAX_AGE = "BREADTH_QUOTE_MAX_AGE"
DEFAULT_MAX_AGE = 90
MIN_MAX_AGE = 10

STATE_FRESH = "fresh"
STATE_STALE = "stale"
STATE_MISSING = "missing"
STATE_INVALID = "invalid"
STATE_DISABLED = "disabled"

STATE_LABEL = {
    STATE_FRESH: "实时快照正常",
    STATE_STALE: "实时快照已过期",
    STATE_MISSING: "未配置实时快照",
    STATE_INVALID: "实时快照不可用",
    STATE_DISABLED: "实时快照已关闭",
}

MARKET_CODE = {"sh": "1", "sz": "0", "bj": "2"}
UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# 路径与环境
# ---------------------------------------------------------------------------


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def default_dir() -> Path:
    return repo_root() / "run"


def resolve_path(override=None) -> Path:
    """快照路径：显式参数 > ``BREADTH_QUOTE`` > ``<仓库>/run/quote_snapshot.json``。"""
    explicit = str(override or "").strip().strip('"')
    if not explicit:
        explicit = (os.environ.get(ENV_QUOTE) or "").strip().strip('"')
    path = Path(explicit).expanduser() if explicit else default_dir() / JSON_FILENAME
    if path.is_dir():
        for name in (JSON_FILENAME, SQLITE_FILENAME):
            if (path / name).is_file():
                return path / name
        return path / JSON_FILENAME
    return path


def max_age_seconds() -> int:
    raw = (os.environ.get(ENV_MAX_AGE) or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_AGE
    except ValueError:
        value = DEFAULT_MAX_AGE
    return max(MIN_MAX_AGE, value)


def is_disabled() -> bool:
    """``BREADTH_QUOTE=0/off`` 时彻底关闭实时源（只走日线）。"""
    raw = (os.environ.get(ENV_QUOTE) or "").strip().lower()
    return raw in ("0", "off", "false", "no", "disable", "disabled")


# ---------------------------------------------------------------------------
# 时间
# ---------------------------------------------------------------------------


def _tz():
    return dt.timezone(dt.timedelta(hours=8))


def _now() -> dt.datetime:
    return dt.datetime.now(_tz())


def parse_ts(value) -> Optional[dt.datetime]:
    """解析 ``YYYY-mm-dd HH:MM:SS`` / ISO8601 / 带 Z；无时区按 +08:00。"""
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


def _fmt_ts(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _number(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


# ---------------------------------------------------------------------------
# 归一
# ---------------------------------------------------------------------------


def code7(code, market=None) -> str:
    """6 位代码 + 市场 → 7 位「市场码+代码」；已经是 7 位则原样返回。"""
    text = str(code or "").strip()
    if len(text) == 7 and text[0] in "012" and text[1:].isdigit():
        return text
    if len(text) != 6 or not text.isdigit():
        return ""
    prefix = MARKET_CODE.get(str(market or "").strip().lower())
    if prefix is None:
        # 与 readside/breadth.py 的规则保持一致：6 开头沪市，其余深市
        prefix = "1" if text[0] == "6" else "0"
    return prefix + text


def _market_of(code6: str) -> str:
    if code6.startswith("6"):
        return "sh"
    return "sz"


def _quote_entry(raw, default_market=None) -> Optional[tuple]:
    """单条行情 → ``(code7, dict)``；字段缺失或明显越界时返回 None。"""
    if not isinstance(raw, dict):
        return None
    market = str(raw.get("market") or default_market or "").strip().lower()
    key = code7(raw.get("code"), market)
    if not key:
        return None
    last = _number(raw.get("last"))
    prev = _number(raw.get("prev_close"))
    pct = _number(raw.get("pct"))
    if pct is None and last is not None and prev:
        pct = (last / prev - 1.0) * 100.0
    if pct is not None and not (-100.0 <= pct <= 100.0):
        return None
    if last is not None and last <= 0:
        last = None
    return key, {
        "code": key,
        "code6": key[1:],
        "market": market or _market_of(key[1:]),
        "name": str(raw.get("name") or "")[:32],
        "last": last,
        "prev_close": prev,
        "pct": round(pct, 4) if pct is not None else None,
        "volume": _number(raw.get("volume")),
        "amount": _number(raw.get("amount")),
        "ts": str(raw.get("ts") or "")[:32],
    }


def _iter_quotes(payload: dict):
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


def _normalize(payload: dict) -> dict:
    """把发布端的快照收敛成本模块内部结构；调用前需已通过 schema 校验。"""
    quotes = {}
    for raw in _iter_quotes(payload):
        item = _quote_entry(raw)
        if item:
            quotes[item[0]] = item[1]
    members = {}
    for raw in payload.get("members") or []:
        if not isinstance(raw, dict):
            continue
        index_code = str(raw.get("index_code") or raw.get("index") or "").strip()
        if len(index_code) == 7:
            index_code = index_code[1:]
        if len(index_code) != 6 or not index_code.isdigit():
            continue
        key = code7(raw.get("member_code") or raw.get("code"), raw.get("market"))
        if not key:
            continue
        members.setdefault(index_code, [])
        if key not in members[index_code]:
            members[index_code].append(key)
    return {"quotes": quotes, "members": {key: sorted(value) for key, value in members.items()}}


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def _read_json(path: Path):
    try:
        with open(str(path), "rb") as handle:
            blob = handle.read()
    except OSError as exc:
        return None, "读取失败：%s" % (exc.strerror or exc)
    try:
        return json.loads(blob.decode("utf-8-sig")), ""
    except (UnicodeDecodeError, ValueError) as exc:
        return None, "JSON 解析失败：%s" % exc


def _read_sqlite(path: Path):
    """只读打开发布端的 SQLite；失败不重试第二次以上的写入。"""
    uri = path.as_uri() + "?mode=ro"
    last_error = ""
    for attempt in range(2):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=1.5)
        except sqlite3.Error as exc:
            return None, "SQLite 打开失败：%s" % exc
        try:
            conn.row_factory = sqlite3.Row
            meta = {str(row["key"]): row["value"] for row in conn.execute("SELECT key, value FROM meta")}
            quotes = [
                {
                    "code": row["code"],
                    "market": row["market"],
                    "name": row["name"],
                    "last": row["last"],
                    "prev_close": row["prev_close"],
                    "pct": row["pct"],
                    "volume": row["volume"],
                    "amount": row["amount"],
                    "ts": row["ts"],
                }
                for row in conn.execute(
                    "SELECT code, market, name, last, prev_close, pct, volume, amount, ts FROM quotes"
                )
            ]
            members = [
                {"index_code": row["index_code"], "member_code": row["member_code"], "market": row["market"]}
                for row in conn.execute("SELECT index_code, member_code, market FROM members")
            ]
            return {"meta": meta, "quotes": quotes, "members": members}, ""
        except sqlite3.Error as exc:
            last_error = "SQLite 读取失败：%s" % exc
            time.sleep(0.03 * (attempt + 1))
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return None, last_error


def _empty(state: str, path: Path, reason: str = "", max_age: int = DEFAULT_MAX_AGE) -> dict:
    return {
        "state": state,
        "state_label": STATE_LABEL.get(state, state),
        "reason": reason,
        "path": str(path),
        "schema": None,
        "source": None,
        "published_at": None,
        "quote_ts": None,
        "age_seconds": None,
        "seq": None,
        "session_state": None,
        "max_age": max_age,
        "warnings": [],
        "quotes": {},
        "members": {},
        "index_pcts": {},
        "stats": {"quotes": 0, "members": 0, "indices": 0},
    }


def load(path=None, now=None, max_age=None) -> dict:
    """读一次快照并判活；任何异常都收敛成 ``state``，绝不抛给调用方。"""
    clock = now or _now()
    limit = max_age if isinstance(max_age, int) and max_age > 0 else max_age_seconds()
    target = resolve_path(path)
    if is_disabled():
        return _empty(STATE_DISABLED, target, "BREADTH_QUOTE 已设为关闭", limit)
    if not target.is_file():
        return _empty(STATE_MISSING, target, "快照文件不存在：%s" % target, limit)

    payload = None
    if target.suffix.lower() in (".sqlite", ".db", ".sqlite3"):
        payload, error = _read_sqlite(target)
        if payload:
            payload = dict(payload.get("meta") or {}, **{"quotes": payload.get("quotes"), "members": payload.get("members")})
    else:
        payload, error = _read_json(target)
    if payload is None:
        return _empty(STATE_INVALID, target, error, limit)
    if not isinstance(payload, dict):
        return _empty(STATE_INVALID, target, "快照顶层不是对象", limit)

    schema = str(payload.get("schema") or "")
    if schema != SCHEMA:
        return _empty(STATE_INVALID, target, "schema 不匹配（期望 %s，实际 %s）" % (SCHEMA, schema or "缺失"), limit)

    published = parse_ts(payload.get("published_at"))
    quoted = parse_ts(payload.get("quote_ts")) or published
    if published is None and quoted is None:
        return _empty(STATE_INVALID, target, "published_at / quote_ts 都无法解析", limit)

    anchor = quoted or published
    age = int((clock - anchor).total_seconds())
    skew = ""
    if age < 0:
        skew = "时间戳晚于本机时钟（时钟偏差 %d 秒），按 0 处理" % (-age)
        age = 0

    normalized = _normalize(payload)
    raw_warnings = payload.get("warnings")
    if isinstance(raw_warnings, str):
        try:
            raw_warnings = json.loads(raw_warnings)
        except ValueError:
            raw_warnings = []
    out = _empty(STATE_FRESH, target, skew, limit)
    out.update(
        {
            "schema": schema,
            "warnings": [str(item)[:200] for item in (raw_warnings or [])][:20],
            "source": str(payload.get("source") or "")[:64] or None,
            "published_at": _fmt_ts(published) if published else None,
            "quote_ts": _fmt_ts(quoted) if quoted else None,
            "age_seconds": age,
            "seq": int(payload.get("seq")) if str(payload.get("seq") or "").isdigit() else None,
            "session_state": str(payload.get("session_state") or "")[:16] or None,
            "quotes": normalized["quotes"],
            "members": normalized["members"],
        }
    )
    out["index_pcts"] = {key[1:]: item for key, item in normalized["quotes"].items() if key[1:] in _index_codes()}
    published_stats = payload.get("stats")
    if isinstance(published_stats, str):
        try:
            published_stats = json.loads(published_stats)
        except ValueError:
            published_stats = {}
    published_stats = published_stats if isinstance(published_stats, dict) else {}

    def _stat(key):
        try:
            return int(published_stats.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    out["stats"] = {
        "quotes": len(normalized["quotes"]),
        "members": sum(len(value) for value in normalized["members"].values()),
        "indices": len(out["index_pcts"]),
        # 下面几项来自发布端：区分「没行情」与「代码没归一」，两者含义不同
        "unique_members": _stat("unique_members") or len(normalized["quotes"]),
        "member_quotes": _stat("member_quotes"),
        "no_quote_members": _stat("no_quote_members"),
        "unit_dropped_members": _stat("unit_dropped_members"),
        "unparsed_members": _stat("unparsed_members"),
    }
    if age > limit:
        out["state"] = STATE_STALE
        out["state_label"] = STATE_LABEL[STATE_STALE]
        out["reason"] = "最后更新距今 %d 秒，超过阈值 %d 秒" % (age, limit)
    return out


_INDEX_CODES_CACHE = {}


def _index_codes() -> frozenset:
    """6 个受监控指数的代码；延迟 import，避免与 ``readside.breadth`` 循环依赖。"""
    cached = _INDEX_CODES_CACHE.get("codes")
    if cached is not None:
        return cached
    try:
        from . import breadth  # noqa: PLC0415 - 延迟导入避免循环

        codes = frozenset(item["code"] for item in breadth.INDEX_DEFS)
    except Exception:  # pragma: no cover - 独立运行时兜底
        codes = frozenset(("000016", "000300", "000688", "000905", "399006", "399330"))
    _INDEX_CODES_CACHE["codes"] = codes
    return codes


def summary(payload: dict) -> dict:
    """给页面/接口用的精简视图（不含逐只行情，避免 payload 变大）。"""
    if not payload:
        return _empty(STATE_MISSING, resolve_path())
    keys = (
        "state",
        "state_label",
        "reason",
        "path",
        "source",
        "published_at",
        "quote_ts",
        "age_seconds",
        "seq",
        "session_state",
        "max_age",
        "warnings",
    )
    out = {key: payload.get(key) for key in keys}
    out["stats"] = payload.get("stats") or {"quotes": 0, "members": 0, "indices": 0}
    return out


def index_quotes(payload: dict) -> dict:
    return (payload or {}).get("index_pcts") or {}


def members_of(payload: dict, index_code: str) -> list:
    return ((payload or {}).get("members") or {}).get(index_code) or []
