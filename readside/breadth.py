# -*- coding: utf-8 -*-
"""指数涨跌 × 成分股涨跌家数的「冰点 / 沸点」监控（只读、离线）。

与 ``docs/integration/breadth-monitor.md`` 对齐的边界：

* **不联网、不写状态库**。所有行情来自通达信本地盘后文件：
  指数与个股都是 ``vipdoc/{sh|sz}/lday/{sh|sz}<code>.day``，每根 32 字节；
* **只写 config 目录**：``breadth.json``（阈值）、``breadth_state.json``（最近一次采集快照）、
  ``breadth_history.jsonl``（状态切换留痕）。绝不打开 ``trader_state.db``；
* 采集既可由 Web 进程的后台循环触发（:func:`collect_and_store`），也可由
  ``scripts/breadth_cli.py`` 在计划任务里跑，两者共用同一份锁与落盘格式；
* 判定只在读取时按**当前配置**重算，所以页面上改阈值立即生效，不需要重新扫盘。

数据口径（做到哪一步标到哪一步）：

====================  ==========================================================
指数涨跌幅           指数 .day 最后两根收盘价；指数文件缺失时回落到跟踪 ETF 并标注
成分股涨跌家数        成分股 .day 最后两根收盘价逐只比较
停牌                 最后一根日线早于指数当日 → 计入 ``suspended``，不参与涨跌家数
新股 / 无前收         只有一根日线或前收 ≤ 0 → 计入 ``no_prev``，不参与涨跌家数
ST                   名称含 ST 只做计数（``st``），默认不剔除
成分股名单            ``T0002/hq_cache/block_zs.dat``，缺失时用
                      ``config/breadth_constituents.json`` 覆盖，都没有则标记 ``none``
盘中实时             两档：优先读金字塔侧车发布的快照（``run/quote_snapshot.json`` 或
                      ``run/quote.sqlite``，见 :mod:`readside.quote_source`）；快照缺失 /
                      过期 / 损坏时**明确降级**为日线并在页面标注，不拿旧值当实时
快照判活             ``quote_ts`` 距今超过 ``BREADTH_QUOTE_MAX_AGE``（默认 90 秒）即过期
====================  ==========================================================
"""

from __future__ import annotations

import datetime as dt
import json
import os
import struct
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

import auto_picks
from . import quote_source

CONFIG_FILENAME = "breadth.json"
STATE_FILENAME = "breadth_state.json"
HISTORY_FILENAME = "breadth_history.jsonl"
CONSTITUENTS_FILENAME = "breadth_constituents.json"

ENV_CONFIG_DIR = "BREADTH_CONFIG_DIR"
ENV_TDX = "BREADTH_TDX"
ENV_SCAN = "BREADTH_SCAN"
ENV_SCAN_INTERVAL = "BREADTH_SCAN_INTERVAL"

DEFAULT_SCAN_INTERVAL = 180
MIN_SCAN_INTERVAL = 30
DEFAULT_REALTIME_INTERVAL = 5
MIN_REALTIME_INTERVAL = 3
DEFAULT_REFRESH_GAP = 10
SCAN_LOCK_STALE_SECONDS = 300

DAY_RECORD_SIZE = 32
BLOCK_HEADER_SIZES = (13, 11)
BLOCK_MAX_RECORDS = 800
HISTORY_LIMIT = 40
HISTORY_MAX_LINES = 2000
HISTORY_KEEP_LINES = 600
WARN_LIMIT = 24

STATUS_ICE = "ice"
STATUS_BOIL = "boil"
STATUS_NORMAL = "normal"
STATUS_UNKNOWN = "unknown"
STATUS_DISABLED = "disabled"
STATUS_LABEL = {
    STATUS_ICE: "冰点保持中",
    STATUS_BOIL: "沸点保持中",
    STATUS_NORMAL: "未触发",
    STATUS_UNKNOWN: "数据缺失",
    STATUS_DISABLED: "未启用",
}
STATUS_RANK = {STATUS_ICE: 0, STATUS_BOIL: 1, STATUS_NORMAL: 2, STATUS_UNKNOWN: 3, STATUS_DISABLED: 4}

# --- 事件式状态机（锁存 + 反向解除）----------------------------------------
#: 触发后保持的状态集合；一旦进入，只有「反向触发」或「解除阈值」才离开，
#: 换日/开盘/行情回落都不重置。
HOLD_STATES = (STATUS_ICE, STATUS_BOIL)
EVENT_TRIGGER = "trigger"
EVENT_RELEASE = "release"
EVENT_SWITCH = "switch"
REASON_CONDITION = "condition"
REASON_REVERSE = "reverse"
REASON_RELEASE = "release_threshold"
REASON_MANUAL = "manual"
REASON_LABEL = {
    REASON_CONDITION: "条件满足",
    REASON_REVERSE: "反向触发",
    REASON_RELEASE: "解除阈值",
    REASON_MANUAL: "手动",
}
EVENT_LABEL = {EVENT_TRIGGER: "触发", EVENT_RELEASE: "解除", EVENT_SWITCH: "反向切换"}
#: 解除阈值默认：上涨/下跌占比 ≥ 60% 且 指数涨跌 ≥ ±0%（Y=0 表示只看方向）。
DEFAULT_RELEASE_SHARE = 0.60
DEFAULT_RELEASE_PCT = 0.0
#: 有效覆盖门槛：有报价成分 / 有效成员 低于它就判「数据未就绪」，不触发也不解除。
DEFAULT_MIN_COVERAGE = 0.80
MIN_COVERAGE_FLOOR = 0.30

QUOTE_MODE_LABEL = {
    "realtime": "金字塔实时行情",
    "eod_today": "今日收盘日线",
    "eod": "盘后日线",
    "intraday_partial": "今日日线（未收盘）",
    "unknown": "无数据",
}

# 用户提供的关注清单（图中共 9 只 ETF）归并到 6 个底层指数；阈值默认值见 docs/integration/breadth-monitor.md §3。
INDEX_DEFS = (
    {
        "code": "000016",
        "market": "sh",
        "name": "上证50",
        "blocks": ("上证50", "上证50指数"),
        "etfs": (("510050", "sh", "50ETF"),),
        "ice": {"down_share": 0.80, "index_pct": -1.5},
        "boil": {"up_share": 0.80, "index_pct": 1.5},
    },
    {
        "code": "000300",
        "market": "sh",
        "name": "沪深300",
        "blocks": ("沪深300", "沪深300指数"),
        "etfs": (("510300", "sh", "华泰柏瑞沪深300ETF"), ("159919", "sz", "嘉实沪深300ETF")),
        "ice": {"down_share": 0.75, "index_pct": -1.5},
        "boil": {"up_share": 0.75, "index_pct": 1.5},
    },
    {
        "code": "000688",
        "market": "sh",
        "name": "科创50",
        "blocks": ("科创50", "科创板50"),
        "etfs": (("588000", "sh", "科创50ETF(沪)"), ("588080", "sh", "易方达科创50ETF")),
        "ice": {"down_share": 0.80, "index_pct": -2.5},
        "boil": {"up_share": 0.80, "index_pct": 2.5},
    },
    {
        "code": "000905",
        "market": "sh",
        "name": "中证500",
        "blocks": ("中证500", "中证500指数"),
        "etfs": (("510500", "sh", "中证500ETF(沪)"), ("159922", "sz", "中证500ETF(深)")),
        "ice": {"down_share": 0.75, "index_pct": -2.0},
        "boil": {"up_share": 0.75, "index_pct": 2.0},
    },
    {
        "code": "399006",
        "market": "sz",
        "name": "创业板指",
        "blocks": ("创业板指", "创业板"),
        "etfs": (("159915", "sz", "创业板ETF"),),
        "ice": {"down_share": 0.75, "index_pct": -2.0},
        "boil": {"up_share": 0.75, "index_pct": 2.0},
    },
    {
        "code": "399330",
        "market": "sz",
        "name": "深证100",
        "blocks": ("深证100", "深证100R"),
        "etfs": (("159901", "sz", "深证100ETF"),),
        "ice": {"down_share": 0.78, "index_pct": -1.8},
        "boil": {"up_share": 0.78, "index_pct": 1.8},
    },
)

DEF_BY_CODE = {item["code"]: item for item in INDEX_DEFS}

_SCAN_LOCK = threading.Lock()
_LAST_SCAN = {"at": 0.0}


class ConfigError(ValueError):
    """页面提交的阈值不合法。"""


# ---------------------------------------------------------------------------
# 时间与小工具
# ---------------------------------------------------------------------------


def _tz():
    return dt.timezone(dt.timedelta(hours=8))


def _now() -> dt.datetime:
    return dt.datetime.now(_tz())


def _fmt_time(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _fmt_date(day: int) -> str:
    text = str(int(day))
    return "%s-%s-%s" % (text[:4], text[4:6], text[6:]) if len(text) == 8 else ""


def _as_float(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _round(value, digits: int = 4) -> Optional[float]:
    number = _as_float(value)
    return None if number is None else round(number, digits)


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------


def config_dir(override: Optional[os.PathLike | str] = None) -> Path:
    """配置目录：默认 ``<仓库根>/config``，可用 ``BREADTH_CONFIG_DIR`` 覆盖。"""
    if override:
        return Path(override).expanduser()
    env = (os.environ.get(ENV_CONFIG_DIR) or "").strip()
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parents[1] / "config"


def resolve_tdx_root(path: Optional[os.PathLike | str] = None) -> str:
    """通达信根目录：显式参数 > ``BREADTH_TDX`` > ``TDX_HOME`` > 部署约定路径。"""
    explicit = str(path or "").strip().strip('"')
    if explicit:
        return auto_picks.resolve_tdx_root(explicit)
    for key in (ENV_TDX, "TDX_HOME"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return auto_picks.resolve_tdx_root(value)
    return auto_picks.resolve_tdx_root(auto_picks.DEFAULT_TDX_ROOT)


def scan_interval_seconds() -> int:
    raw = (os.environ.get(ENV_SCAN_INTERVAL) or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_SCAN_INTERVAL
    except ValueError:
        value = DEFAULT_SCAN_INTERVAL
    return max(MIN_SCAN_INTERVAL, value)


def realtime_interval_seconds() -> int:
    """有实时快照时的采集间隔（秒），``BREADTH_REALTIME_INTERVAL`` 可调，最小 3 秒。"""
    raw = (os.environ.get("BREADTH_REALTIME_INTERVAL") or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_REALTIME_INTERVAL
    except ValueError:
        value = DEFAULT_REALTIME_INTERVAL
    return max(MIN_REALTIME_INTERVAL, value)


def effective_interval(live: Optional[dict] = None) -> int:
    """当前该用哪个采集间隔：实时源新鲜 → 秒级；否则日线节奏。"""
    state = (live if isinstance(live, dict) else quote_source.load()).get("state")
    if state == quote_source.STATE_FRESH:
        return min(scan_interval_seconds(), realtime_interval_seconds())
    return scan_interval_seconds()


def scan_enabled() -> bool:
    raw = (os.environ.get(ENV_SCAN) or "").strip().lower()
    return raw not in ("0", "false", "off", "no", "disabled")


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def _default_index_config(defn: dict) -> dict:
    return {
        "code": defn["code"],
        "name": defn["name"],
        "enabled": True,
        "block_name": None,
        "ice": {"down_share": defn["ice"]["down_share"], "index_pct": defn["ice"]["index_pct"], "down_count": None},
        "boil": {"up_share": defn["boil"]["up_share"], "index_pct": defn["boil"]["index_pct"], "up_count": None},
        # 解除阈值：留空（null）= 只认「反向触发」，不做阈值解除
        "release": {
            "ice": {"up_share": DEFAULT_RELEASE_SHARE, "index_pct": DEFAULT_RELEASE_PCT},
            "boil": {"down_share": DEFAULT_RELEASE_SHARE, "index_pct": -DEFAULT_RELEASE_PCT},
        },
        "min_coverage": None,
    }


def default_config() -> dict:
    return {
        "version": 1,
        "updated_at": None,
        "enabled": True,
        "min_coverage": DEFAULT_MIN_COVERAGE,
        "indices": [_default_index_config(defn) for defn in INDEX_DEFS],
    }


def _share(value, fallback: float) -> float:
    """占比阈值：接受 0~1 或 0~100（大于 1 视为百分数），收敛到 [0.05, 1]。"""
    number = _as_float(value)
    if number is None:
        return fallback
    if number > 1:
        number = number / 100.0
    return round(min(1.0, max(0.05, number)), 4)


def _index_pct(value, fallback: float, side: str) -> float:
    number = _as_float(value)
    if number is None:
        return fallback
    if side == STATUS_ICE:
        return round(min(0.0, max(-30.0, number)), 2)
    return round(max(0.0, min(30.0, number)), 2)


def _count(value) -> Optional[int]:
    number = _as_float(value)
    if number is None or number <= 0:
        return None
    return int(min(100000, round(number)))


def _coverage_value(value, fallback) -> float:
    """覆盖门槛：接受 0~1 或 0~100，收敛到 [0.3, 1]。"""
    number = _as_float(value)
    if number is None:
        return fallback
    if number > 1:
        number = number / 100.0
    return round(min(1.0, max(MIN_COVERAGE_FLOOR, number)), 4)


def _share_pick(raw: dict, key: str, base):
    """解除阈值的占比：``key`` 显式出现且为空 → None（只认反向触发）。"""
    if key not in raw:
        return base
    value = raw.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _share(value, base if base is not None else DEFAULT_RELEASE_SHARE)


def _pct_pick(raw: dict, key: str, base, negative: bool):
    if key not in raw:
        return base
    value = raw.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    number = _as_float(value)
    if number is None:
        return None
    if negative:
        return round(min(0.0, max(-30.0, -abs(number))), 2)
    return round(max(0.0, min(30.0, abs(number))), 2)


def _normalize_release(raw, defn: dict, base: Optional[dict]) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    base = base if isinstance(base, dict) else {}
    ice_raw = raw.get("ice") if isinstance(raw.get("ice"), dict) else {}
    boil_raw = raw.get("boil") if isinstance(raw.get("boil"), dict) else {}
    base_ice = base.get("ice") if isinstance(base.get("ice"), dict) else {}
    base_boil = base.get("boil") if isinstance(base.get("boil"), dict) else {}
    return {
        "ice": {
            "up_share": _share_pick(ice_raw, "up_share", base_ice.get("up_share", DEFAULT_RELEASE_SHARE)),
            "index_pct": _pct_pick(ice_raw, "index_pct", base_ice.get("index_pct", DEFAULT_RELEASE_PCT), False),
        },
        "boil": {
            "down_share": _share_pick(boil_raw, "down_share", base_boil.get("down_share", DEFAULT_RELEASE_SHARE)),
            "index_pct": _pct_pick(boil_raw, "index_pct", base_boil.get("index_pct", -DEFAULT_RELEASE_PCT), True),
        },
    }


def _normalize_index(raw: dict, defn: dict, current: Optional[dict] = None) -> dict:
    """把任意来源的单条配置收敛成合法结构；缺失字段回落到默认值。"""
    base = current or _default_index_config(defn)
    raw = raw if isinstance(raw, dict) else {}
    ice_raw = raw.get("ice") if isinstance(raw.get("ice"), dict) else {}
    boil_raw = raw.get("boil") if isinstance(raw.get("boil"), dict) else {}
    base_ice = base.get("ice") or {}
    base_boil = base.get("boil") or {}
    enabled = raw.get("enabled", base.get("enabled", True))
    block_name = raw.get("block_name", base.get("block_name"))
    return {
        "code": defn["code"],
        "name": defn["name"],
        "enabled": bool(enabled) if isinstance(enabled, bool) else True,
        "block_name": str(block_name).strip() if isinstance(block_name, str) and block_name.strip() else None,
        "ice": {
            "down_share": _share(ice_raw.get("down_share", base_ice.get("down_share")), defn["ice"]["down_share"]),
            "index_pct": _index_pct(ice_raw.get("index_pct", base_ice.get("index_pct")), defn["ice"]["index_pct"], STATUS_ICE),
            "down_count": _count(ice_raw.get("down_count", base_ice.get("down_count"))),
        },
        "boil": {
            "up_share": _share(boil_raw.get("up_share", base_boil.get("up_share")), defn["boil"]["up_share"]),
            "index_pct": _index_pct(boil_raw.get("index_pct", base_boil.get("index_pct")), defn["boil"]["index_pct"], STATUS_BOIL),
            "up_count": _count(boil_raw.get("up_count", base_boil.get("up_count"))),
        },
        "release": _normalize_release(raw.get("release"), defn, base.get("release")),
        "min_coverage": _coverage_value(raw.get("min_coverage"), base.get("min_coverage")),
    }


def normalize_config(raw, current: Optional[dict] = None) -> dict:
    """把外部 JSON 合并成完整配置；未知指数忽略，缺项回落默认值。"""
    raw = raw if isinstance(raw, dict) else {}
    current_by_code = {}
    if isinstance(current, dict):
        for item in current.get("indices") or []:
            if isinstance(item, dict) and item.get("code"):
                current_by_code[str(item["code"])] = item
    incoming = {}
    for item in raw.get("indices") or []:
        if isinstance(item, dict) and str(item.get("code") or "").strip() in DEF_BY_CODE:
            incoming[str(item["code"]).strip()] = item
    indices = []
    for defn in INDEX_DEFS:
        code = defn["code"]
        indices.append(
            _normalize_index(
                incoming.get(code, {}),
                defn,
                current_by_code.get(code),
            )
        )
    enabled = raw.get("enabled", True if not isinstance(current, dict) else current.get("enabled", True))
    fallback_cov = (current or {}).get("min_coverage", DEFAULT_MIN_COVERAGE) if isinstance(current, dict) else DEFAULT_MIN_COVERAGE
    min_coverage = _coverage_value(raw.get("min_coverage"), fallback_cov)
    if "min_coverage" in raw and raw.get("min_coverage") is None:
        min_coverage = DEFAULT_MIN_COVERAGE
    for item in indices:
        if item.get("min_coverage") is None:
            item["min_coverage"] = min_coverage
    return {
        "version": 1,
        "updated_at": raw.get("updated_at") or (current or {}).get("updated_at"),
        "enabled": bool(enabled) if isinstance(enabled, bool) else True,
        "min_coverage": min_coverage,
        "indices": indices,
    }


def load_config(override: Optional[os.PathLike | str] = None) -> dict:
    """读取配置；缺失 / 损坏时回落默认值，并把原因放进 ``meta``，绝不抛异常。"""
    path = config_dir(override) / CONFIG_FILENAME
    meta = {"path": str(path), "source": "default", "error": "", "warnings": []}
    if not path.is_file():
        meta["warnings"].append("配置文件不存在，使用内置默认阈值：%s" % path)
        return {"config": default_config(), "meta": meta}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        meta["source"] = "invalid"
        meta["error"] = "配置文件无法解析：%s" % exc
        meta["warnings"].append(meta["error"] + "（已回落默认阈值）")
        return {"config": default_config(), "meta": meta}
    if not isinstance(raw, dict):
        meta["source"] = "invalid"
        meta["error"] = "配置文件顶层不是对象"
        meta["warnings"].append(meta["error"] + "（已回落默认阈值）")
        return {"config": default_config(), "meta": meta}
    known = {str(item.get("code")).strip() for item in raw.get("indices") or [] if isinstance(item, dict)}
    unknown = sorted(code for code in known if code and code not in DEF_BY_CODE)
    if unknown:
        meta["warnings"].append("配置里有未支持的指数代码，已忽略：%s" % "、".join(unknown))
    meta["source"] = "file"
    return {"config": normalize_config(raw), "meta": meta}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    # 不用 write_text(newline=...)，Path.write_text 的 newline 参数要 Python 3.10+，
    # 终端策略侧可能是 3.9。
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(str(tmp), str(path))


def save_config(payload, override: Optional[os.PathLike | str] = None) -> dict:
    """页面保存阈值：只写 ``breadth.json``，不碰状态库。"""
    if not isinstance(payload, dict):
        raise ConfigError("请求体必须是 JSON 对象")
    if "indices" in payload and not isinstance(payload.get("indices"), list):
        raise ConfigError("indices 必须是数组")
    if "indices" not in payload and "enabled" not in payload:
        raise ConfigError("请求体缺少 indices / enabled 字段")
    for item in payload.get("indices") or []:
        code = str(item.get("code") or "").strip() if isinstance(item, dict) else ""
        if code not in DEF_BY_CODE:
            raise ConfigError("不支持的指数代码：%s" % (code or "(空)"))
    loaded = load_config(override)
    meta = loaded["meta"]
    config = normalize_config(payload, loaded["config"])
    config["updated_at"] = _fmt_time(_now())
    path = config_dir(override) / CONFIG_FILENAME
    try:
        _atomic_write(path, json.dumps(config, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        raise ConfigError("无法写入配置文件：%s" % exc) from exc
    meta = dict(meta)
    meta["source"] = "file"
    meta["error"] = ""
    return {"config": config, "meta": meta}


# ---------------------------------------------------------------------------
# 通达信文件读取
# ---------------------------------------------------------------------------


def day_path(root: str, market: str, code: str) -> str:
    folder = "sh" if str(market).lower() == "sh" else "sz"
    return os.path.join(str(root), "vipdoc", folder, "lday", "%s%s.day" % (folder, code))


def read_day_tail(path, count: int = 2) -> list:
    """只读最后 ``count`` 根日线：``[(YYYYMMDD:int, close:float), ...]``。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    if size < DAY_RECORD_SIZE:
        return []
    total = size // DAY_RECORD_SIZE
    take = min(int(count), total)
    if take <= 0:
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(size - take * DAY_RECORD_SIZE)
            blob = handle.read(take * DAY_RECORD_SIZE)
    except OSError:
        return []
    rows = []
    for index in range(len(blob) // DAY_RECORD_SIZE):
        chunk = blob[index * DAY_RECORD_SIZE : (index + 1) * DAY_RECORD_SIZE]
        day, _open, _high, _low, close, _amount, _volume, _reserved = struct.unpack("<IIIIIfII", chunk)
        if day < 19900101 or day > 22000101 or close <= 0:
            continue
        rows.append((int(day), close / 100.0))
    return rows


def _pct(rows) -> Optional[float]:
    if len(rows) < 2:
        return None
    prev_close = rows[-2][1]
    if prev_close <= 0:
        return None
    return round((rows[-1][1] / prev_close - 1.0) * 100.0, 2)


def _market_of_code(code: str) -> str:
    text = str(code or "").strip()
    if text[:2] in ("60", "68", "11", "50", "51", "56", "58", "90", "88"):
        return "sh"
    return "sz"


def _parse_block_dat(path) -> dict:
    """解析通达信板块成分文件（block_zs.dat / block.dat）。

    记录结构：板块名 9 字节（GBK）+ 2 字节 + 成分数 2 字节 + 每只 7 字节
    「市场码 + 6 位代码」。不同版本头部差 2 字节，这里两种都试，取解析最完整的一种。
    """
    try:
        blob = Path(path).read_bytes()
    except OSError:
        return {}
    best = {}
    for header in BLOCK_HEADER_SIZES:
        records = {}
        offset = 0
        guard = 0
        while offset + header <= len(blob) and guard < BLOCK_MAX_RECORDS:
            guard += 1
            name = blob[offset : offset + 9].split(b"\x00")[0].decode("gbk", "ignore").strip()
            try:
                count = struct.unpack_from("<H", blob, offset + header - 2)[0]
            except struct.error:
                break
            start = offset + header
            end = start + count * 7
            if not name or count <= 0 or end > len(blob):
                break
            codes = []
            for index in range(count):
                text = blob[start + index * 7 : start + (index + 1) * 7].decode("ascii", "ignore")
                if len(text) != 7 or text[0] not in "012" or not text[1:].isdigit():
                    codes = []
                    break
                codes.append(text)
            if not codes:
                break
            records[name] = codes
            offset = end
        if sum(len(v) for v in records.values()) > sum(len(v) for v in best.values()):
            best = records
    return best


def _load_names(root: str) -> dict:
    try:
        return auto_picks.load_names(root) or {}
    except Exception:  # pragma: no cover - 名称只是锦上添花
        return {}


def _load_calendar(root: str) -> list:
    try:
        return auto_picks.load_calendar(root) or []
    except Exception:  # pragma: no cover - 日历只用于新鲜度提示
        return []


def _load_override_members(directory: Path) -> dict:
    """``breadth_constituents.json``：{"000300": ["1600000", ...]}，作为 block 缺失时的兜底。"""
    path = directory / CONSTITUENTS_FILENAME
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for code, members in raw.items():
        if str(code).strip() not in DEF_BY_CODE or not isinstance(members, list):
            continue
        codes = []
        for item in members:
            text = str(item or "").strip().strip('"')
            if len(text) == 6 and text.isdigit():
                text = ("1" if _market_of_code(text) == "sh" else "0") + text
            if len(text) == 7 and text[0] in "012" and text[1:].isdigit():
                codes.append(text)
        if codes:
            out[str(code).strip()] = codes
    return out


def _pick_block(blocks: dict, wanted: Optional[str], aliases: Iterable[str]) -> Optional[str]:
    if wanted and wanted in blocks:
        return wanted
    for name in aliases:
        if name in blocks:
            return name
    for name in blocks:
        for alias in aliases:
            if alias and alias in name:
                return name
    return None


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------


def _session_state(now: dt.datetime) -> str:
    if now.weekday() >= 5:
        return "closed"
    minutes = now.hour * 60 + now.minute
    if minutes < 9 * 60 + 30:
        return "pre_open"
    if minutes < 11 * 60 + 30:
        return "trading"
    if minutes < 13 * 60:
        return "lunch"
    if minutes < 15 * 60:
        return "trading"
    return "closed"


def _quote_mode(data_date: str, now: dt.datetime) -> str:
    if not data_date:
        return "unknown"
    if data_date == now.strftime("%Y-%m-%d"):
        return "intraday_partial" if _session_state(now) in ("trading", "lunch") else "eod_today"
    return "eod"


def _index_change(root: str, cfg: dict, defn: dict) -> dict:
    """指数涨跌幅；指数文件缺失时回落到跟踪 ETF。"""
    rows = read_day_tail(day_path(root, defn["market"], defn["code"]), 2)
    source = "index"
    if not rows:
        for code, market, _name in defn["etfs"]:
            rows = read_day_tail(day_path(root, market, code), 2)
            if rows:
                source = "etf:%s" % code
                break
    return {
        "rows": rows,
        "source": source,
        "close": rows[-1][1] if rows else None,
        "prev_close": rows[-2][1] if len(rows) >= 2 else None,
        "bar_date": _fmt_date(rows[-1][0]) if rows else None,
        "index_pct": _pct(rows),
    }


def _member_change(root: str, member: str, ref_date: int, cache: dict, names: dict) -> dict:
    """单只成分股相对上一根日线的涨跌；结果按代码缓存，多个指数共用一次读取。"""
    code7 = str(member)
    cached = cache.get(code7)
    if cached is not None:
        return cached
    market = "sh" if code7[0] == "1" else ("bj" if code7[0] == "2" else "sz")
    rows = read_day_tail(day_path(root, market, code7[1:]), 2)
    name = names.get(code7[1:]) or ""
    is_st = "ST" in name.upper()
    if not rows:
        result = {"kind": "missing", "pct": None, "st": is_st, "name": name}
    elif ref_date and rows[-1][0] < ref_date:
        result = {"kind": "suspended", "pct": None, "st": is_st, "name": name}
    elif len(rows) < 2 or rows[-2][1] <= 0:
        result = {"kind": "no_prev", "pct": None, "st": is_st, "name": name}
    else:
        result = {"kind": "traded", "pct": round((rows[-1][1] / rows[-2][1] - 1.0) * 100.0, 2), "st": is_st, "name": name}
    cache[code7] = result
    return result


def _count_members(root: str, members, ref_date: int, cache: dict, names: dict) -> dict:
    counts = {"up": 0, "down": 0, "flat": 0, "traded": 0, "suspended": 0, "no_prev": 0, "missing": 0, "st": 0}
    for member in members:
        item = _member_change(root, member, ref_date, cache, names)
        if item["st"]:
            counts["st"] += 1
        kind = item["kind"]
        if kind == "traded":
            counts["traded"] += 1
            pct = item["pct"]
            if pct > 0:
                counts["up"] += 1
            elif pct < 0:
                counts["down"] += 1
            else:
                counts["flat"] += 1
        elif kind == "suspended":
            counts["suspended"] += 1
        elif kind == "no_prev":
            counts["no_prev"] += 1
        else:
            counts["missing"] += 1
    counts["members"] = len(members)
    return counts


def _count_realtime_members(quotes: dict, members) -> dict:
    """用实时快照里的涨跌幅统计家数；没有报价的成员计入 ``missing``，不猜涨跌。"""
    counts = {"up": 0, "down": 0, "flat": 0, "traded": 0, "suspended": 0, "no_prev": 0, "missing": 0, "st": 0}
    for member in members:
        item = (quotes or {}).get(str(member))
        if not item or item.get("pct") is None:
            counts["missing"] += 1
            continue
        counts["traded"] += 1
        pct = item["pct"]
        if pct > 0:
            counts["up"] += 1
        elif pct < 0:
            counts["down"] += 1
        else:
            counts["flat"] += 1
        if "ST" in str(item.get("name") or "").upper():
            counts["st"] += 1
    counts["members"] = len(members)
    counts["source"] = "realtime"
    return counts


def _realtime_warning(live: dict) -> str:
    """实时源不可用时给页面的那句话；可用时返回空串。"""
    state = (live or {}).get("state")
    if state == quote_source.STATE_STALE:
        return "实时快照已过期（%s 秒前，阈值 %s 秒），已回退日线：%s" % (
            live.get("age_seconds"),
            live.get("max_age"),
            live.get("reason") or "",
        )
    if state == quote_source.STATE_INVALID:
        return "实时快照不可用，已回退日线：%s" % (live.get("reason") or "格式不符")
    return ""


def collect(
    tdx_root: Optional[os.PathLike | str] = None,
    config: Optional[dict] = None,
    now: Optional[dt.datetime] = None,
    directory: Optional[os.PathLike | str] = None,
) -> dict:
    """扫一遍 TDX 本地日线，产出快照（不含状态判定，判定在读取时按当前配置重算）。

    实时快照（``readside.quote_source``）可用时优先用它，日线退居兜底；
    不可用/过期时**照旧**用日线，并把原因写进 ``warnings`` 与 ``realtime.reason``。
    """
    clock = now or _now()
    root = resolve_tdx_root(tdx_root)
    target_dir = config_dir(directory)
    cfg = config or load_config(directory)["config"]
    live = quote_source.load(now=clock)
    realtime_ok = live.get("state") == quote_source.STATE_FRESH
    snapshot = {
        "version": 1,
        "generated_at": _fmt_time(clock),
        "tdx_root": root,
        "data_date": None,
        "quote_mode": "unknown",
        "quote_source": "realtime" if realtime_ok else "eod",
        "session_state": _session_state(clock),
        "realtime": quote_source.summary(live),
        "warnings": [],
        "indices": [],
    }
    warnings = snapshot["warnings"]

    tdx_ready = bool(root) and os.path.isdir(os.path.join(root, "vipdoc"))
    if not tdx_ready:
        warnings.append("通达信目录不存在或没有 vipdoc：%s" % (root or "(未配置)"))
        snapshot["error"] = "tdx_not_found"
        if not realtime_ok:
            note = _realtime_warning(live)
            if note:
                warnings.append(note)
            snapshot["warnings"] = warnings[:WARN_LIMIT]
            return snapshot
        warnings.append("通达信日线不可用：指数与成分股全部改用实时快照")

    blocks = {}
    if tdx_ready:
        block_path = os.path.join(root, "T0002", "hq_cache", "block_zs.dat")
        if os.path.isfile(block_path):
            blocks = _parse_block_dat(block_path)
            if not blocks:
                warnings.append("block_zs.dat 解析为空，成分股名单需要 breadth_constituents.json 兜底")
        else:
            warnings.append("未找到 T0002/hq_cache/block_zs.dat，成分股名单需要 breadth_constituents.json 兜底")

    overrides = _load_override_members(target_dir)
    names = _load_names(root) if tdx_ready else {}
    if tdx_ready and not names:
        warnings.append("未读到 infoharbor_ex.code，ST 家数无法统计（不影响涨跌家数）")

    cache: dict = {}
    data_dates = []
    for item in cfg.get("indices") or []:
        defn = DEF_BY_CODE.get(item["code"])
        if not defn:
            continue
        enabled = item.get("enabled", True)
        change = _index_change(root, cfg, defn)
        bar_date = change["bar_date"]
        bar_day = 0
        if bar_date:
            data_dates.append(bar_date)
            bar_day = int(bar_date.replace("-", ""))

        index_pct = change["index_pct"]
        index_close = change["close"]
        prev_close = change["prev_close"]
        index_source = change["source"]
        row_quote_source = "eod"
        live_index = quote_source.index_quotes(live).get(defn["code"]) if realtime_ok else None
        if live_index and live_index.get("pct") is not None:
            index_pct = round(float(live_index["pct"]), 2)
            index_close = live_index.get("last")
            prev_close = live_index.get("prev_close")
            index_source = "realtime"
            row_quote_source = "realtime"
            if live.get("quote_ts"):
                bar_date = live["quote_ts"][:10]

        counts = None
        member_source = "none"
        block_name = None
        live_members = quote_source.members_of(live, defn["code"]) if realtime_ok else []
        members = live_members or overrides.get(defn["code"])
        if live_members:
            member_source = "realtime"
        elif members:
            member_source = "config"
        else:
            block_name = _pick_block(blocks, item.get("block_name"), defn["blocks"])
            if block_name:
                members = blocks.get(block_name) or []
                member_source = "block_zs.dat"
        if enabled and members:
            if realtime_ok and index_pct is not None:
                counts = _count_realtime_members(live["quotes"], members)
            elif bar_day:
                counts = _count_members(root, members, bar_day, cache, names)
        elif enabled and not members:
            warnings.append("%s 没有成分股名单（block_zs.dat 里找不到 %s）" % (defn["name"], "/".join(defn["blocks"])))

        etfs = []
        if tdx_ready:
            for code, market, name in defn["etfs"]:
                rows = read_day_tail(day_path(root, market, code), 2)
                etfs.append(
                    {
                        "code": code,
                        "market": market,
                        "name": name,
                        "close": rows[-1][1] if rows else None,
                        "pct": _pct(rows),
                        "bar_date": _fmt_date(rows[-1][0]) if rows else None,
                    }
                )

        if enabled and not change["rows"] and row_quote_source != "realtime":
            warnings.append("%s 指数日线缺失（%s）" % (defn["name"], defn["code"]))

        snapshot["indices"].append(
            {
                "code": defn["code"],
                "name": defn["name"],
                "market": defn["market"],
                "enabled": bool(enabled),
                "bar_date": bar_date,
                "index_close": index_close,
                "prev_close": prev_close,
                "index_pct": index_pct,
                "index_source": index_source,
                "quote_source": row_quote_source,
                "counts": counts,
                "constituents": {
                    "source": member_source,
                    "block": block_name,
                    "members": len(members) if members else 0,
                },
                "etfs": etfs,
            }
        )

    if realtime_ok and live.get("quote_ts"):
        snapshot["data_date"] = live["quote_ts"][:10]
        snapshot["quote_mode"] = "realtime"
    else:
        snapshot["data_date"] = max(data_dates) if data_dates else None
        snapshot["quote_mode"] = _quote_mode(snapshot["data_date"] or "", clock)

    if realtime_ok:
        for note in (live.get("warnings") or [])[:2]:
            warnings.append("实时源：%s" % note)
    elif live.get("state") == quote_source.STATE_STALE:
        warnings.append(_realtime_warning(live))
    elif live.get("state") == quote_source.STATE_INVALID:
        warnings.append(_realtime_warning(live))

    calendar = _load_calendar(root) if tdx_ready else []
    snapshot["calendar_lag"] = _calendar_lag(calendar, snapshot["data_date"])
    snapshot["warnings"] = warnings[:WARN_LIMIT]
    return snapshot


def _calendar_lag(calendar, data_date: Optional[str]) -> Optional[int]:
    """TDX 日历里晚于数据日期的交易日数量；日历缺失时返回 None。"""
    if not calendar or not data_date:
        return None
    target = int(str(data_date).replace("-", ""))
    return sum(1 for day in calendar if int(day) > target)


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


def _condition(key: str, label: str, actual, threshold, op: str, unit: str) -> dict:
    ok = False
    if actual is not None and threshold is not None:
        ok = actual >= threshold if op == ">=" else actual <= threshold
    return {
        "key": key,
        "label": label,
        "actual": actual,
        "threshold": threshold,
        "op": op,
        "unit": unit,
        "ok": bool(ok),
    }


def _share_pct(value) -> Optional[float]:
    number = _as_float(value)
    return None if number is None else round(number * 100.0, 1)


def _coverage_ratio(counts) -> Optional[float]:
    """有报价成分 / 有效成员；返回 0~1，无法计算时 None。"""
    if not isinstance(counts, dict):
        return None
    members = int(counts.get("members") or 0)
    if members <= 0:
        return None
    traded = int(counts.get("traded") or 0)
    return round(min(1.0, float(traded) / members), 4)


def _release_rule(item: dict, side: str) -> dict:
    rel = item.get("release") if isinstance(item.get("release"), dict) else {}
    raw = rel.get(side) if isinstance(rel.get(side), dict) else {}
    key = "up_share" if side == "ice" else "down_share"
    share = _as_float(raw.get(key))
    pct = _as_float(raw.get("index_pct"))
    return {
        "share": None if share is None else round(min(1.0, max(0.05, share)), 4),
        "index_pct": pct,
    }


def _release_eval(rule: dict, direction: str, shares, index_pct) -> dict:
    """解除阈值判定：``up`` 解除冰点，``down`` 解除沸点。"""
    share = rule.get("share")
    need_pct = rule.get("index_pct")
    enabled = share is not None or need_pct is not None
    label = "上涨占比" if direction == "up" else "下跌占比"
    actual = (shares or {}).get("up" if direction == "up" else "down")
    actual_pct = _share_pct(actual)
    need_share_pct = _share_pct(share) if share is not None else None
    conditions = []
    if share is not None:
        conditions.append(_condition("release_share", label, actual_pct, need_share_pct, ">=", "%"))
    if need_pct is not None:
        target = abs(need_pct) if direction == "up" else -abs(need_pct)
        conditions.append(
            _condition("release_index_pct", "指数涨跌", index_pct, target,
                       ">=" if direction == "up" else "<=", "%")
        )
    return {
        "enabled": bool(enabled),
        "ok": bool(enabled and conditions and all(cond["ok"] for cond in conditions)),
        "conditions": conditions,
        "share_pct": need_share_pct,
        "index_pct": None if need_pct is None else round(need_pct, 2),
        "progress": {"label": label, "actual_pct": actual_pct, "need_pct": need_share_pct},
    }


def _next_hold(prev, ice_hit: bool, boil_hit: bool, release_ice: bool, release_boil: bool):
    """锁存状态机：返回 ``(新状态, 事件)``；事件为空表示保持。

    * 正常 + 条件 → 触发（冰点/沸点同时命中时按冰点，沿用旧口径）；
    * 冰点保持 + 沸点条件 → 反向切换；沸点保持对称；
    * 保持中命中解除阈值 → 回正常；
    * 其余情况一律保持，**换日/行情回落都不重置**。
    """
    prev = prev if prev in HOLD_STATES or prev == STATUS_NORMAL else STATUS_NORMAL
    if prev == STATUS_ICE:
        if boil_hit:
            return STATUS_BOIL, EVENT_SWITCH
        if release_ice:
            return STATUS_NORMAL, EVENT_RELEASE
        return STATUS_ICE, ""
    if prev == STATUS_BOIL:
        if ice_hit:
            return STATUS_ICE, EVENT_SWITCH
        if release_boil:
            return STATUS_NORMAL, EVENT_RELEASE
        return STATUS_BOIL, ""
    if ice_hit:
        return STATUS_ICE, EVENT_TRIGGER
    if boil_hit:
        return STATUS_BOIL, EVENT_TRIGGER
    return STATUS_NORMAL, ""


def _parse_time(value) -> Optional[dt.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                parsed = dt.datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
        else:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_tz())


def _hold_live(entry: Optional[dict], clock: dt.datetime) -> dict:
    """把持久化的锁存记录换算成页面要的持续时长 / 跨日天数。"""
    entry = entry if isinstance(entry, dict) else {}
    since = _parse_time(entry.get("since"))
    since_date = entry.get("since_date") or (since.strftime("%Y-%m-%d") if since else None)
    hours = None
    if since is not None:
        hours = round(max(0.0, (clock - since).total_seconds()) / 3600.0, 1)
    cross_days = None
    if since_date:
        try:
            cross_days = (clock.date() - dt.date.fromisoformat(since_date)).days + 1
        except ValueError:
            cross_days = None
    return {
        "state": entry.get("state"),
        "since": entry.get("since"),
        "since_date": since_date,
        "duration_hours": hours,
        "cross_days": cross_days,
        "trigger": entry.get("trigger") or {},
        "released_at": entry.get("released_at"),
    }


def _hold_note(row: dict) -> str:
    pct = row.get("index_pct")
    shares = row.get("shares") or {}
    pct_text = "—" if pct is None else "%+.2f%%" % pct
    if shares:
        return "指数 %s · 上涨 %.1f%% / 下跌 %.1f%%" % (pct_text, shares["up"] * 100, shares["down"] * 100)
    return "指数 %s" % pct_text


def evaluate_index(
    item: dict,
    snap: Optional[dict],
    hold: Optional[dict] = None,
    now: Optional[dt.datetime] = None,
    allow_transition: bool = False,
) -> dict:
    """单指数判定（事件式锁存）。

    ``allow_transition=False`` 时只按已持久化的锁存状态展示（GET 用，不产生新事件）；
    采集/保存阈值时才置 True，由 :func:`_record_latch` 落盘并留痕。
    """
    clock = now or _now()
    defn = DEF_BY_CODE[item["code"]]
    thresholds = {
        "ice": {
            "down_share_pct": _share_pct(item["ice"].get("down_share")),
            "index_pct": item["ice"].get("index_pct"),
            "down_count": item["ice"].get("down_count"),
        },
        "boil": {
            "up_share_pct": _share_pct(item["boil"].get("up_share")),
            "index_pct": item["boil"].get("index_pct"),
            "up_count": item["boil"].get("up_count"),
        },
    }
    release_rules = {"ice": _release_rule(item, "ice"), "boil": _release_rule(item, "boil")}
    min_coverage = _as_float(item.get("min_coverage"))
    if min_coverage is None:
        min_coverage = DEFAULT_MIN_COVERAGE
    row = {
        "code": defn["code"],
        "name": defn["name"],
        "market": defn["market"],
        "enabled": bool(item.get("enabled", True)),
        "status": STATUS_DISABLED,
        "status_label": STATUS_LABEL[STATUS_DISABLED],
        "status_note": "",
        "index_pct": None,
        "index_close": None,
        "prev_close": None,
        "bar_date": None,
        "index_source": None,
        "quote_source": None,
        "counts": None,
        "shares": None,
        "thresholds": thresholds,
        "conditions": {"ice": [], "boil": []},
        "etfs": [],
        "constituents": {"source": "none", "block": None, "members": 0},
        "ready": False,
        "coverage": None,
        "min_coverage": min_coverage,
        "hold": _hold_live(hold, clock),
        "latch_event": "",
        "release": {
            "ice": _release_eval(release_rules["ice"], "up", None, None),
            "boil": _release_eval(release_rules["boil"], "down", None, None),
        },
        "defaults": {
            "ice": {"down_share_pct": _share_pct(defn["ice"]["down_share"]), "index_pct": defn["ice"]["index_pct"]},
            "boil": {"up_share_pct": _share_pct(defn["boil"]["up_share"]), "index_pct": defn["boil"]["index_pct"]},
            "release": {
                "ice": {"up_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": DEFAULT_RELEASE_PCT},
                "boil": {"down_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": -DEFAULT_RELEASE_PCT},
            },
            "min_coverage_pct": _share_pct(DEFAULT_MIN_COVERAGE),
        },
    }
    if not item.get("enabled", True):
        row["status_note"] = "该指数未启用监控"
        return row

    prev_state = (hold or {}).get("state")
    prev_state = prev_state if prev_state in HOLD_STATES else STATUS_NORMAL

    if not snap:
        if hold:
            row["status"] = prev_state
            row["status_label"] = STATUS_LABEL[prev_state]
            row["status_note"] = "数据未就绪（没有行情快照）：保持上次状态，不触发也不解除"
        else:
            row["status"] = STATUS_UNKNOWN
            row["status_label"] = STATUS_LABEL[STATUS_UNKNOWN]
            row["status_note"] = "尚未采集到该指数的日线数据"
        return row

    counts = snap.get("counts")
    index_pct = _as_float(snap.get("index_pct"))
    row.update(
        {
            "index_pct": index_pct,
            "index_close": snap.get("index_close"),
            "prev_close": snap.get("prev_close"),
            "bar_date": snap.get("bar_date"),
            "index_source": snap.get("index_source"),
            "quote_source": snap.get("quote_source"),
            "etfs": snap.get("etfs") or [],
            "constituents": snap.get("constituents") or {"source": "none", "block": None, "members": 0},
        }
    )
    if counts:
        traded = int(counts.get("traded") or 0)
        row["counts"] = {
            "up": int(counts.get("up") or 0),
            "down": int(counts.get("down") or 0),
            "flat": int(counts.get("flat") or 0),
            "traded": traded,
            "suspended": int(counts.get("suspended") or 0),
            "no_prev": int(counts.get("no_prev") or 0),
            "missing": int(counts.get("missing") or 0),
            "st": int(counts.get("st") or 0),
            "members": int(counts.get("members") or 0),
        }
        if traded > 0:
            row["shares"] = {
                "up": round(row["counts"]["up"] / traded, 4),
                "down": round(row["counts"]["down"] / traded, 4),
                "flat": round(row["counts"]["flat"] / traded, 4),
            }

    coverage = _coverage_ratio(row["counts"])
    row["coverage"] = coverage
    if coverage is None and not row["shares"]:
        if hold:
            row["status"] = prev_state
            row["status_label"] = STATUS_LABEL[prev_state]
            row["status_note"] = "数据未就绪（指数或成分股家数缺失）：保持上次状态，不触发也不解除"
        else:
            row["status"] = STATUS_UNKNOWN
            row["status_label"] = STATUS_LABEL[STATUS_UNKNOWN]
            row["status_note"] = "指数涨跌幅或成分股家数缺失"
        return row

    ready = coverage is not None and coverage >= min_coverage and index_pct is not None and bool(row["shares"])
    row["ready"] = bool(ready)
    row["release"] = {
        "ice": _release_eval(release_rules["ice"], "up", row["shares"], index_pct),
        "boil": _release_eval(release_rules["boil"], "down", row["shares"], index_pct),
    }

    if not ready:
        row["status"] = prev_state if hold else STATUS_NORMAL
        row["status_label"] = STATUS_LABEL[row["status"]]
        reasons = []
        if coverage is None:
            reasons.append("成分家数未知")
        elif coverage < min_coverage:
            reasons.append("有报价成分覆盖 %.1f%% < %.0f%%" % (coverage * 100, min_coverage * 100))
        if index_pct is None:
            reasons.append("指数涨跌幅缺失")
        row["status_note"] = "数据未就绪（%s）：不触发也不解除，维持上次状态" % "、".join(reasons or ["样本不足"])
        return row

    down_share_pct = _share_pct(row["shares"]["down"])
    up_share_pct = _share_pct(row["shares"]["up"])
    ice_conditions = [
        _condition("down_share", "下跌占比", down_share_pct, thresholds["ice"]["down_share_pct"], ">=", "%"),
        _condition("index_pct", "指数涨跌", index_pct, thresholds["ice"]["index_pct"], "<=", "%"),
    ]
    if thresholds["ice"]["down_count"]:
        ice_conditions.insert(0, _condition("down_count", "下跌家数", row["counts"]["down"], thresholds["ice"]["down_count"], ">=", "家"))
    boil_conditions = [
        _condition("up_share", "上涨占比", up_share_pct, thresholds["boil"]["up_share_pct"], ">=", "%"),
        _condition("index_pct", "指数涨跌", index_pct, thresholds["boil"]["index_pct"], ">=", "%"),
    ]
    if thresholds["boil"]["up_count"]:
        boil_conditions.insert(0, _condition("up_count", "上涨家数", row["counts"]["up"], thresholds["boil"]["up_count"], ">=", "家"))
    row["conditions"] = {"ice": ice_conditions, "boil": boil_conditions}

    ice_hit = all(cond["ok"] for cond in ice_conditions)
    boil_hit = all(cond["ok"] for cond in boil_conditions)
    if ice_hit and boil_hit:
        # 阈值互相矛盾时冰点优先，并在说明里点出来，避免页面出现两个状态。
        ice_hit, boil_hit = True, False

    new_state, event = _next_hold(prev_state, ice_hit, boil_hit,
                                  row["release"]["ice"]["ok"], row["release"]["boil"]["ok"])
    row["status"] = new_state
    row["status_label"] = STATUS_LABEL[new_state]
    if event and not allow_transition:
        # GET 只展示已持久化状态：若此刻会变化，先透出「待下一轮生效」，不改写状态
        row["status"] = prev_state
        row["status_label"] = STATUS_LABEL[prev_state]
        new_state = prev_state
        event = ""

    if event == EVENT_TRIGGER:
        row["latch_event"] = event
        if allow_transition:
            row["hold"] = {
                "state": new_state,
                "since": _fmt_time(clock),
                "since_date": clock.strftime("%Y-%m-%d"),
                "duration_hours": 0.0,
                "cross_days": 1,
                "trigger": _trigger_payload(row, snap or {}, clock),
                "released_at": None,
            }
        row["status_note"] = "%s条件满足 → 进入%s（%s）" % (
            "冰点" if new_state == STATUS_ICE else "沸点",
            STATUS_LABEL[new_state],
            _hold_note(row),
        )
    elif event == EVENT_SWITCH:
        row["latch_event"] = event
        if allow_transition:
            row["hold"] = {
                "state": new_state,
                "since": _fmt_time(clock),
                "since_date": clock.strftime("%Y-%m-%d"),
                "duration_hours": 0.0,
                "cross_days": 1,
                "trigger": _trigger_payload(row, snap or {}, clock),
                "released_at": None,
            }
        row["status_note"] = "反向触发：%s → %s（%s）" % (
            STATUS_LABEL[prev_state], STATUS_LABEL[new_state], _hold_note(row)
        )
    elif event == EVENT_RELEASE:
        rule = row["release"]["ice"] if prev_state == STATUS_ICE else row["release"]["boil"]
        progress = rule.get("progress") or {}
        row["latch_event"] = event
        row["status_note"] = "解除%s：%s %.1f%% ≥ %.0f%%%s" % (
            STATUS_LABEL[prev_state],
            progress.get("label") or "解除阈值",
            progress.get("actual_pct") or 0.0,
            progress.get("need_pct") or 0.0,
            ("，指数 %+.2f%%" % index_pct) if index_pct is not None else "",
        )
    elif new_state in HOLD_STATES:
        row["status_note"] = "保持中：%s（触发条件已不满足也不回落，等待反向信号或解除阈值）" % _hold_note(row)
    else:
        row["status_note"] = _note_text(row)
    return row


def _note_text(row: dict) -> str:
    """一句话说明触发/未触发的原因，用于卡片和切换记录。"""
    counts = row.get("counts") or {}
    shares = row.get("shares") or {}
    pct = row.get("index_pct")
    pct_text = "—" if pct is None else "%+.2f%%" % pct
    traded = counts.get("traded") or 0
    hits = []
    if row["status"] == STATUS_ICE:
        head = "普跌"
        conds = row["conditions"]["ice"]
    elif row["status"] == STATUS_BOIL:
        head = "普涨"
        conds = row["conditions"]["boil"]
    else:
        conds = []
        hits = [cond for cond in row["conditions"]["ice"] + row["conditions"]["boil"] if cond["ok"]]
        head = "部分条件命中" if hits else "未触发"
    if conds:
        parts = []
        for cond in conds:
            if cond["key"] == "index_pct":
                parts.append("指数 %s" % pct_text)
            elif cond["key"].endswith("count"):
                parts.append("%s %s/%s" % (cond["label"], cond["actual"], traded or "—"))
            else:
                parts.append("%s %.1f%%" % (cond["label"], cond["actual"] or 0))
        return "%s：%s" % (head, " · ".join(parts))
    parts = ["指数 %s" % pct_text]
    if shares:
        parts.append("上涨 %.1f%% / 下跌 %.1f%%" % (shares["up"] * 100, shares["down"] * 100))
    if hits:
        parts.append("仅命中 " + "、".join(cond["label"] for cond in hits))
    return "%s：%s" % (head, " · ".join(parts))


# ---------------------------------------------------------------------------
# 新鲜度
# ---------------------------------------------------------------------------


def freshness(snapshot: dict, now: Optional[dt.datetime] = None) -> dict:
    """数据新鲜度：实时 / 今日收盘 / 盘中未更新 / 落后 N 个交易日，逐档说清。

    实时源可用时给 ``level=ok``；实时源过期/损坏时，**日线照旧可用**，但整体标成
    ``warn``/``bad`` 并在 ``label`` 里写明“实时源停更、已回退日线”，页面据此不得把
    旧值当实时。
    """
    clock = now or _now()
    snapshot = snapshot or {}
    live = snapshot.get("realtime") or {}
    if snapshot.get("quote_mode") == "realtime" or live.get("state") == quote_source.STATE_FRESH:
        age = live.get("age_seconds")
        session = snapshot.get("session_state") or _session_state(clock)
        label = "实时行情（金字塔）"
        if age is not None:
            label += " · %.0f 秒前更新" % age
        if live.get("session_state") == "closed":
            label += " · 休市"
        return {
            "data_date": snapshot.get("data_date"),
            "quote_mode": "realtime",
            "quote_mode_label": QUOTE_MODE_LABEL["realtime"],
            "session_state": session,
            "lag_trading_days": snapshot.get("calendar_lag"),
            "is_stale": False,
            "level": "ok",
            "label": label,
            "realtime_state": live.get("state"),
            "realtime_age_seconds": age,
            "realtime_label": live.get("state_label"),
        }

    base = _freshness_daily(snapshot, clock)
    state = live.get("state")
    if state in (quote_source.STATE_STALE, quote_source.STATE_INVALID):
        age = live.get("age_seconds")
        reason = live.get("reason") or ""
        if state == quote_source.STATE_STALE:
            head = "实时源停更（%s 秒前，阈值 %s 秒）" % (age, live.get("max_age"))
        else:
            head = "实时源不可用"
        base["level"] = "bad" if state == quote_source.STATE_INVALID else ("bad" if base["is_stale"] else "warn")
        base["label"] = "%s · 已回退日线：%s" % (head, base["label"])
        base["realtime_reason"] = reason
    elif state == quote_source.STATE_MISSING:
        base["realtime_reason"] = live.get("reason") or ""
    base["realtime_state"] = state
    base["realtime_age_seconds"] = live.get("age_seconds")
    base["realtime_label"] = live.get("state_label")
    return base


def _freshness_daily(snapshot: dict, clock: dt.datetime) -> dict:
    data_date = snapshot.get("data_date")
    session = snapshot.get("session_state") or _session_state(clock)
    mode = snapshot.get("quote_mode") or _quote_mode(data_date or "", clock)
    lag = snapshot.get("calendar_lag")
    today = clock.strftime("%Y-%m-%d")
    if not data_date:
        return {
            "data_date": None,
            "quote_mode": "unknown",
            "quote_mode_label": QUOTE_MODE_LABEL["unknown"],
            "session_state": session,
            "lag_trading_days": lag,
            "is_stale": True,
            "level": "bad",
            "label": "尚无行情数据",
        }
    level = "ok"
    is_stale = False
    if mode == "intraday_partial":
        level = "warn"
        label = "盘中 · 今日日线未收盘（通达信日线，非逐笔实时）"
    elif data_date == today:
        label = "今日收盘数据（通达信日线）"
        if session in ("trading", "lunch"):
            level = "warn"
    elif session in ("trading", "lunch"):
        is_stale = True
        level = "bad"
        label = "盘中 · 日线仍停在 %s（非实时）" % data_date
    elif lag:
        is_stale = True
        level = "warn" if lag <= 1 else "bad"
        label = "盘后数据 · 落后 %d 个交易日（最新 %s）" % (lag, data_date)
    else:
        level = "warn"
        label = "盘后数据 · 最新为 %s（非今日）" % data_date
    return {
        "data_date": data_date,
        "quote_mode": mode,
        "quote_mode_label": QUOTE_MODE_LABEL.get(mode, QUOTE_MODE_LABEL["unknown"]),
        "session_state": session,
        "lag_trading_days": lag,
        "is_stale": is_stale,
        "level": level,
        "label": label,
    }


# ---------------------------------------------------------------------------
# 落盘：快照 / 切换留痕
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_snapshot(directory: Optional[os.PathLike | str] = None) -> dict:
    return _read_json(config_dir(directory) / STATE_FILENAME) or {}


def read_history(directory: Optional[os.PathLike | str] = None, limit: int = HISTORY_LIMIT) -> list:
    path = config_dir(directory) / HISTORY_FILENAME
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries = []
    for line in reversed(lines):
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except ValueError:
            continue
        if isinstance(item, dict):
            entries.append(item)
        if len(entries) >= max(1, int(limit)):
            break
    return entries


def _append_history(entries: list, directory: Path) -> None:
    if not entries:
        return
    path = directory / HISTORY_FILENAME
    existing = []
    if path.is_file():
        try:
            existing = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            existing = []
    lines = existing + [json.dumps(item, ensure_ascii=False, sort_keys=True) for item in entries]
    if len(lines) > HISTORY_MAX_LINES:
        lines = lines[-HISTORY_KEEP_LINES:]
    _atomic_write(path, "\n".join(lines) + "\n")


def _load_latch(snapshot: dict) -> dict:
    """读出锁存表；旧版只有 ``last_status`` 时迁移成锁存种子，避免升级丢状态。"""
    latch = snapshot.get("latch")
    if isinstance(latch, dict) and latch:
        return {str(code): entry for code, entry in latch.items() if isinstance(entry, dict)}
    seeded = {}
    last = snapshot.get("last_status")
    if isinstance(last, dict):
        since = snapshot.get("generated_at") or snapshot.get("data_date")
        for code, state in last.items():
            if state in HOLD_STATES:
                seeded[str(code)] = {
                    "state": state,
                    "since": since,
                    "since_date": (str(since)[:10] if since else snapshot.get("data_date")),
                    "trigger": {"at": since, "data_date": snapshot.get("data_date"), "migrated": True},
                    "released_at": None,
                }
    return seeded


def _trigger_payload(row: dict, snapshot: dict, clock: dt.datetime) -> dict:
    counts = row.get("counts") or {}
    shares = row.get("shares") or {}
    return {
        "at": _fmt_time(clock),
        "index_pct": row.get("index_pct"),
        "up_share": shares.get("up"),
        "down_share": shares.get("down"),
        "traded": counts.get("traded"),
        "members": counts.get("members"),
        "quote_mode": snapshot.get("quote_mode"),
        "data_date": snapshot.get("data_date"),
    }


def _record_latch(
    snapshot: dict,
    rows: list,
    directory: Path,
    clock: dt.datetime,
    previous: Optional[dict] = None,
) -> list:
    """把本轮的状态迁移写进锁存表与 ``breadth_history.jsonl``。

    只有 ``row["latch_event"]`` 非空（真正的进入/解除/反向切换）才留痕；
    同状态重复采集不写，符合「事件式」口径。
    """
    latch = dict(previous) if isinstance(previous, dict) else _load_latch(snapshot)
    last = dict(snapshot.get("last_status") or {})
    entries = []
    now_text = _fmt_time(clock)
    today = clock.strftime("%Y-%m-%d")
    for row in rows:
        if row["status"] == STATUS_DISABLED:
            continue
        code = row["code"]
        event = row.get("latch_event") or ""
        last[code] = row["status"]
        if not event:
            continue
        old = latch.get(code) if isinstance(latch.get(code), dict) else {}
        prev_state = old.get("state")
        if event == EVENT_RELEASE:
            reason = REASON_RELEASE
        elif event == EVENT_SWITCH:
            reason = REASON_REVERSE
        else:
            reason = REASON_CONDITION
        entry = {
            "ts": now_text,
            "data_date": snapshot.get("data_date"),
            "code": code,
            "name": row["name"],
            "event": event,
            "event_label": EVENT_LABEL.get(event, event),
            "reason": reason,
            "reason_label": REASON_LABEL.get(reason, reason),
            "from": prev_state,
            "to": row["status"],
            "from_label": STATUS_LABEL.get(prev_state, "") if prev_state else "首次采集",
            "to_label": row["status_label"],
            "hold": {
                "since": old.get("since"),
                "trigger": old.get("trigger") or {},
            },
            "index_pct": row.get("index_pct"),
            "counts": row.get("counts"),
            "shares": row.get("shares"),
            "thresholds": row.get("thresholds"),
            "release": row.get("release"),
            "note": row.get("status_note"),
        }
        entries.append(entry)
        if event == EVENT_RELEASE:
            kept = dict(old)
            kept.update(
                {
                    "state": STATUS_NORMAL,
                    "since": now_text,
                    "since_date": today,
                    "released_at": now_text,
                    "released_at_state": prev_state,
                }
            )
            latch[code] = kept
        else:
            latch[code] = {
                "state": row["status"],
                "since": now_text,
                "since_date": today,
                "trigger": _trigger_payload(row, snapshot, clock),
                "released_at": None,
                "released_at_state": None,
            }
    snapshot["latch"] = latch
    snapshot["last_status"] = last
    _append_history(entries, directory)
    return entries


def store_snapshot(snapshot: dict, rows: list, directory: Optional[os.PathLike | str] = None) -> None:
    target = config_dir(directory)
    snapshot["evaluated_at"] = _fmt_time(_now())
    snapshot["summary"] = summarize(rows)
    _atomic_write(target / STATE_FILENAME, json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def summarize(rows: list) -> dict:
    summary = {
        "ice": 0,
        "boil": 0,
        "normal": 0,
        "unknown": 0,
        "disabled": 0,
        "members": 0,
        "traded": 0,
        "ready": 0,
        "not_ready": 0,
    }
    for row in rows:
        summary[row["status"]] = summary.get(row["status"], 0) + 1
        counts = row.get("counts") or {}
        summary["members"] += int(counts.get("members") or 0)
        summary["traded"] += int(counts.get("traded") or 0)
        if row["status"] in (STATUS_DISABLED, STATUS_UNKNOWN):
            continue
        if row.get("ready"):
            summary["ready"] += 1
        else:
            summary["not_ready"] += 1
    return summary


def evaluate_all(
    config: dict,
    snapshot: dict,
    now: Optional[dt.datetime] = None,
    allow_transition: bool = False,
) -> list:
    """按配置重算所有指数；``allow_transition=True`` 时才会产出迁移事件。"""
    snapshot = snapshot or {}
    by_code = {}
    for item in snapshot.get("indices") or []:
        if isinstance(item, dict) and item.get("code"):
            by_code[str(item["code"])] = item
    latch = _load_latch(snapshot)
    rows = []
    for item in config.get("indices") or []:
        entry = latch.get(str(item.get("code")))
        rows.append(
            evaluate_index(
                item,
                by_code.get(item["code"]),
                hold=entry,
                now=now,
                allow_transition=allow_transition,
            )
        )
    return rows


# ---------------------------------------------------------------------------
# 对外：采集一次 / 组装页面数据
# ---------------------------------------------------------------------------


class _FileLock:
    """跨进程单飞：Web 后台循环与计划任务同时采集时只让一个跑。"""

    def __init__(self, path: Path, stale_seconds: int = SCAN_LOCK_STALE_SECONDS):
        self.path = Path(path)
        self.stale_seconds = stale_seconds
        self.owned = False

    def _stale(self) -> bool:
        try:
            return time.time() - self.path.stat().st_mtime > self.stale_seconds
        except OSError:
            return True

    def acquire(self) -> bool:
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._stale():
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                return False
            except OSError:
                return False
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("%d %s" % (os.getpid(), _fmt_time(_now())))
            self.owned = True
            return True
        return False

    def release(self) -> None:
        if not self.owned:
            return
        try:
            self.path.unlink()
        except OSError:
            pass
        self.owned = False


def collect_and_store(
    tdx_root: Optional[os.PathLike | str] = None,
    directory: Optional[os.PathLike | str] = None,
    now: Optional[dt.datetime] = None,
    min_gap: float = 0,
) -> dict:
    """采集一次并落盘；返回 ``status``：ok / throttled / busy / disabled / error。

    只写 config 目录下的快照与留痕文件，不打开状态库。
    """
    clock = now or _now()
    started = time.monotonic()
    target = config_dir(directory)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"status": "error", "message": "无法创建配置目录：%s" % exc, "duration_ms": 0}
    loaded = load_config(directory)
    cfg = loaded["config"]

    if not cfg.get("enabled", True):
        return {"status": "disabled", "message": "监控已在配置里关闭（breadth.json enabled=false）", "duration_ms": 0}

    with _SCAN_LOCK:
        if min_gap and _LAST_SCAN["at"] and (time.monotonic() - _LAST_SCAN["at"]) < min_gap:
            return {
                "status": "throttled",
                "message": "距上次采集不足 %d 秒" % int(min_gap),
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        _LAST_SCAN["at"] = time.monotonic()

    lock = _FileLock(target / ".breadth-scan.lock")
    if not lock.acquire():
        return {
            "status": "busy",
            "message": "已有采集任务在运行",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    try:
        previous = read_snapshot(directory)
        snapshot = collect(tdx_root=tdx_root, config=cfg, now=clock, directory=directory)
        # 锁存跨采集/跨重启/跨日继承：新快照不覆盖上一轮的锁存表
        snapshot["latch"] = _load_latch(previous)
        rows = evaluate_all(cfg, snapshot, now=clock, allow_transition=True)
        changes = _record_latch(snapshot, rows, target, clock, snapshot["latch"])
        snapshot["config_source"] = loaded["meta"]["source"]
        store_snapshot(snapshot, rows, directory)
    except OSError as exc:
        return {
            "status": "error",
            "message": "采集落盘失败：%s" % exc,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    finally:
        lock.release()
    return {
        "status": "ok",
        "message": "已采集 %d 个指数，状态变化 %d 条" % (len(rows), len(changes)),
        "changes": len(changes),
        "data_date": snapshot.get("data_date"),
        "quote_mode": snapshot.get("quote_mode"),
        "summary": summarize(rows),
        "warnings": snapshot.get("warnings") or [],
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def reevaluate_and_store(directory: Optional[os.PathLike | str] = None, now: Optional[dt.datetime] = None) -> list:
    """阈值改动后不重新扫盘，直接用已有快照重算状态并按需留痕、落盘。"""
    clock = now or _now()
    target = config_dir(directory)
    snapshot = read_snapshot(directory)
    if not snapshot:
        return []
    cfg = load_config(directory)["config"]
    snapshot["latch"] = _load_latch(snapshot)
    rows = evaluate_all(cfg, snapshot, now=clock, allow_transition=True)
    changes = _record_latch(snapshot, rows, target, clock, snapshot["latch"])
    store_snapshot(snapshot, rows, directory)
    return changes


def manual_release(
    code: Optional[str] = None,
    directory: Optional[os.PathLike | str] = None,
    now: Optional[dt.datetime] = None,
) -> dict:
    """手动解除锁存（reason=manual）：把指定指数或全部保持态置回正常并留痕。"""
    clock = now or _now()
    target = config_dir(directory)
    snapshot = read_snapshot(directory)
    if not snapshot:
        return {"status": "empty", "message": "还没有采集快照，无法手动解除", "changes": 0}
    latch = _load_latch(snapshot)
    wanted = [str(code)] if code else list(latch.keys())
    entries = []
    now_text = _fmt_time(clock)
    today = clock.strftime("%Y-%m-%d")
    for item in wanted:
        entry = latch.get(item)
        if not isinstance(entry, dict) or entry.get("state") not in HOLD_STATES:
            continue
        prev_state = entry["state"]
        kept = dict(entry)
        kept.update(
            {
                "state": STATUS_NORMAL,
                "since": now_text,
                "since_date": today,
                "released_at": now_text,
                "released_at_state": prev_state,
            }
        )
        latch[item] = kept
        defn = DEF_BY_CODE.get(item) or {}
        entries.append(
            {
                "ts": now_text,
                "data_date": snapshot.get("data_date"),
                "code": item,
                "name": defn.get("name") or item,
                "event": EVENT_RELEASE,
                "event_label": EVENT_LABEL[EVENT_RELEASE],
                "reason": REASON_MANUAL,
                "reason_label": REASON_LABEL[REASON_MANUAL],
                "from": prev_state,
                "to": STATUS_NORMAL,
                "from_label": STATUS_LABEL.get(prev_state, ""),
                "to_label": STATUS_LABEL[STATUS_NORMAL],
                "hold": {"since": entry.get("since"), "trigger": entry.get("trigger") or {}},
                "index_pct": (entry.get("trigger") or {}).get("index_pct"),
                "counts": None,
                "shares": None,
                "thresholds": None,
                "note": "手动解除%s" % STATUS_LABEL.get(prev_state, ""),
            }
        )
    if not entries:
        return {"status": "noop", "message": "当前没有处于保持中的指数", "changes": 0}
    last = dict(snapshot.get("last_status") or {})
    for entry in entries:
        last[entry["code"]] = STATUS_NORMAL
    snapshot["latch"] = latch
    snapshot["last_status"] = last
    _append_history(entries, target)
    rows = evaluate_all(load_config(directory)["config"], snapshot, now=clock, allow_transition=False)
    store_snapshot(snapshot, rows, directory)
    return {"status": "ok", "message": "已手动解除 %d 个指数" % len(entries), "changes": len(entries)}


def build_payload(
    directory: Optional[os.PathLike | str] = None,
    now: Optional[dt.datetime] = None,
    config_payload: Optional[dict] = None,
) -> dict:
    """页面 GET /api/breadth 的完整返回；任何异常都降级成同形状结构。"""
    clock = now or _now()
    loaded = config_payload or load_config(directory)
    cfg = loaded["config"]
    meta = loaded["meta"]
    snapshot = read_snapshot(directory)
    rows = evaluate_all(cfg, snapshot, now=clock, allow_transition=False)
    summary = summarize(rows)
    fresh = freshness(snapshot, clock)

    warnings = list(meta.get("warnings") or [])
    for item in snapshot.get("warnings") or []:
        if item not in warnings:
            warnings.append(item)

    realtime_on = (snapshot.get("quote_source") or "") == "realtime"
    if not snapshot:
        status, message = "empty", "尚未采集：等待后台定时采集，或点「重新采集」/运行 scripts/breadth_cli.py scan"
    elif not fresh["data_date"]:
        status, message = "unavailable", "没有可用的日线数据，检查通达信目录与盘后下载"
    elif summary["traded"] == 0 and realtime_on:
        status, message = "empty", "实时行情已就绪，但成分股名单/报价缺失：等发布器补 members，或用 config/breadth_constituents.json"
    elif summary["traded"] == 0:
        status, message = "empty", "指数有数据，但成分股涨跌家数缺失（检查 block_zs.dat 或 breadth_constituents.json）"
    else:
        status, message = "ok", ""

    degraded = ""
    if meta["source"] == "invalid":
        degraded = "config_invalid"
    elif status == "empty":
        degraded = "no_data"
    elif status == "unavailable":
        degraded = "data_unavailable"

    return {
        "status": status,
        "message": message,
        "degraded": degraded,
        "enabled": bool(cfg.get("enabled", True)),
        "data_date": fresh["data_date"],
        "data_ts": snapshot.get("generated_at"),
        "collected_at": snapshot.get("generated_at"),
        "quote_mode": fresh["quote_mode"],
        "quote_mode_label": fresh["quote_mode_label"],
        "quote_source": snapshot.get("quote_source") or ("realtime" if fresh["quote_mode"] == "realtime" else "eod"),
        "realtime": snapshot.get("realtime") or quote_source.summary(None),
        "freshness": fresh,
        "summary": summary,
        "indices": rows,
        "warnings": warnings[:WARN_LIMIT],
        "history": read_history(directory),
        "config": {
            "source": meta["source"],
            "path": meta["path"],
            "error": meta["error"],
            "updated_at": cfg.get("updated_at"),
            "enabled": bool(cfg.get("enabled", True)),
        },
        "scan": {
            "interval_seconds": effective_interval(snapshot.get("realtime")),
            "daily_interval_seconds": scan_interval_seconds(),
            "realtime_interval_seconds": realtime_interval_seconds(),
            "enabled": scan_enabled(),
            "tdx_root": resolve_tdx_root(),
        },
        "state_machine": {
            "style": "latching",
            "hold_states": list(HOLD_STATES),
            "events": EVENT_LABEL,
            "reasons": REASON_LABEL,
            "min_coverage_pct": _share_pct(_coverage_value(cfg.get("min_coverage"), DEFAULT_MIN_COVERAGE)),
            "release_defaults": {
                "ice": {"up_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": DEFAULT_RELEASE_PCT},
                "boil": {"down_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": -DEFAULT_RELEASE_PCT},
            },
            "can_manual_release": True,
            "note": "触发后保持，换日不重置；只有反向触发或解除阈值才回正常",
        },
    }


def unavailable_payload(message: str = "市场温度数据不可读") -> dict:
    """采集/配置层意外异常时的同形状降级结构。"""
    return {
        "status": "unavailable",
        "message": message,
        "degraded": "data_unavailable",
        "enabled": True,
        "data_date": None,
        "data_ts": None,
        "collected_at": None,
        "quote_mode": "unknown",
        "quote_mode_label": QUOTE_MODE_LABEL["unknown"],
        "quote_source": "eod",
        "realtime": quote_source.summary(None),
        "freshness": {
            "data_date": None,
            "quote_mode": "unknown",
            "quote_mode_label": QUOTE_MODE_LABEL["unknown"],
            "session_state": _session_state(_now()),
            "lag_trading_days": None,
            "is_stale": True,
            "level": "bad",
            "label": "尚无行情数据",
        },
        "summary": {"ice": 0, "boil": 0, "normal": 0, "unknown": 0, "disabled": 0, "members": 0, "traded": 0},
        "indices": [],
        "warnings": [message],
        "history": [],
        "config": {"source": "unknown", "path": str(config_dir() / CONFIG_FILENAME), "error": "", "updated_at": None, "enabled": True},
        "scan": {"interval_seconds": scan_interval_seconds(), "daily_interval_seconds": scan_interval_seconds(),
                 "realtime_interval_seconds": realtime_interval_seconds(), "enabled": scan_enabled(),
                 "tdx_root": resolve_tdx_root()},
        "state_machine": {
            "style": "latching",
            "hold_states": list(HOLD_STATES),
            "events": EVENT_LABEL,
            "reasons": REASON_LABEL,
            "min_coverage_pct": _share_pct(DEFAULT_MIN_COVERAGE),
            "release_defaults": {
                "ice": {"up_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": DEFAULT_RELEASE_PCT},
                "boil": {"down_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": -DEFAULT_RELEASE_PCT},
            },
            "can_manual_release": False,
            "note": "触发后保持，换日不重置；只有反向触发或解除阈值才回正常",
        },
    }


def config_payload_for_page(directory: Optional[os.PathLike | str] = None) -> dict:
    """阈值表单用的配置视图（含默认值与生效值）。"""
    loaded = load_config(directory)
    cfg = loaded["config"]
    rows = []
    for item in cfg["indices"]:
        defn = DEF_BY_CODE[item["code"]]
        release = item.get("release") or {}
        coverage = _coverage_value(item.get("min_coverage"), cfg.get("min_coverage", DEFAULT_MIN_COVERAGE))
        rows.append(
            {
                "code": item["code"],
                "name": item["name"],
                "enabled": item["enabled"],
                "block_name": item["block_name"],
                "blocks": list(defn["blocks"]),
                "etfs": [{"code": code, "market": market, "name": name} for code, market, name in defn["etfs"]],
                "ice": {
                    "down_share_pct": _share_pct(item["ice"]["down_share"]),
                    "index_pct": item["ice"]["index_pct"],
                    "down_count": item["ice"]["down_count"],
                },
                "boil": {
                    "up_share_pct": _share_pct(item["boil"]["up_share"]),
                    "index_pct": item["boil"]["index_pct"],
                    "up_count": item["boil"]["up_count"],
                },
                "release": {
                    "ice": {
                        "up_share_pct": _share_pct((release.get("ice") or {}).get("up_share")),
                        "index_pct": (release.get("ice") or {}).get("index_pct"),
                    },
                    "boil": {
                        "down_share_pct": _share_pct((release.get("boil") or {}).get("down_share")),
                        "index_pct": (release.get("boil") or {}).get("index_pct"),
                    },
                },
                "min_coverage_pct": _share_pct(coverage),
                "defaults": {
                    "ice": {
                        "down_share_pct": _share_pct(defn["ice"]["down_share"]),
                        "index_pct": defn["ice"]["index_pct"],
                    },
                    "boil": {
                        "up_share_pct": _share_pct(defn["boil"]["up_share"]),
                        "index_pct": defn["boil"]["index_pct"],
                    },
                    "release": {
                        "ice": {"up_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": DEFAULT_RELEASE_PCT},
                        "boil": {"down_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": -DEFAULT_RELEASE_PCT},
                    },
                    "min_coverage_pct": _share_pct(DEFAULT_MIN_COVERAGE),
                },
            }
        )
    return {
        "config": cfg,
        "meta": loaded["meta"],
        "indices": rows,
        "state_machine": {
            "min_coverage_pct": _share_pct(_coverage_value(cfg.get("min_coverage"), DEFAULT_MIN_COVERAGE)),
            "release_defaults": {
                "ice": {"up_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": DEFAULT_RELEASE_PCT},
                "boil": {"down_share_pct": _share_pct(DEFAULT_RELEASE_SHARE), "index_pct": -DEFAULT_RELEASE_PCT},
            },
        },
    }
