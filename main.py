# -*- coding: utf-8 -*-
"""多标的池 + 日线30均线 + 5分钟金叉/死叉 交易策略

策略逻辑
    读取多个标的池（终端【交易工具】-【标的池】），每个池独立参数：
        可交易股票个数 max_symbols、单只买入金额 buy_amount、止盈 take_profit、止损 stop_loss
    买入：所属池还有仓位名额时，同时满足
          ① 日线 30 均线向上（最新一根 MA30 > 上一根 MA30）
          ② 5 分钟图 MA5 向上金叉 MA10（上穿 + MA5 自身向上）
    卖出：① 5 分钟图 MA5 死叉 MA20
          ② 收盘价触及该池止盈价（成本 * (1 + take_profit)）
          ③ 收盘价触及该池止损价（成本 * (1 - stop_loss)）

参数与状态
    参数、持仓、浮盈、止盈止损价通过 state_store（SQLite）与 console.py 窗体共享，
    窗体改参数后策略在 PARAM_RELOAD_SECONDS 内自动生效，无需重启。

运行
    1. token：写入同目录 token.local，或设置环境变量 GM_TOKEN（不把 token 写进源码）
    2. 交易账户：写入同目录 account.local 或环境变量 GM_ACCOUNT_ID；
       run() 不接受账户参数，下单时以 account 参数带上（留空则用终端策略关联的默认账户）
    3. strategy_id：在终端新建策略后复制过来填到 STRATEGY_ID
    4. MODE 选 'live'（仿真/实盘）或 'backtest'
"""

import os
import re
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# protobuf 兼容：gm SDK(3.0.193) 只兼容 protobuf<4，本机全局是 7.x（onnxruntime 要求 >=4.25），
# 不能全局降级。首选项目内 vendor/（protobuf==3.20.3）——把它排在 sys.path 最前面，
# gm 用兼容版本，全局环境不受影响。
VENDOR_DIR = os.path.join(BASE_DIR, "vendor")
if os.path.isdir(VENDOR_DIR) and VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)

# 兜底：若没有 vendor/ 而用的是 protobuf>=4，pb_compat 会在进程内切纯 Python 实现并补 label。
# 必须在 import gm.api 之前完成。
import pb_compat

pb_compat.apply()

from gm.api import *  # noqa: F401,F403  (SDK 统一导出)

from signals import (
    sma,
    is_ma_rising,
    golden_cross,
    death_cross,
    cross_strength,
    to_closes,
)
from state_store import Store, db_path

import security_names
import pool_ops
from tdx_blocks import (
    append_symbols,
    read_blk_file,
    remove_symbols,
    resolve_blk_path,
)

# ==================== 配置区 ====================

MODE = "live"  # 'live' 仿真/实盘；'backtest' 回测
STRATEGY_ID = "52663679-e353-11f1-b36a-00090faa0001"  # 终端新建策略后生成的策略ID

TOKEN_ENV = "GM_TOKEN"
TOKEN_FILE = "token.local"

ACCOUNT_ENV = "GM_ACCOUNT_ID"
ACCOUNT_FILE = "account.local"

# 运行期由 main() 解析后填充；下单时作为 account 参数传给 order_* 接口
ACCOUNT_ID = ""
# 当前 SDK 的 order_* 是否接受 account 参数（个别版本不支持时自动降级）
_ACCOUNT_PARAM_OK = True

# 定时器回调里要用的上下文（init 时写入）
_LIVE_CONTEXT = None
# 最近一次持仓查询是否成功（成功但为空 = 账户确实没持仓）
_POSITION_QUERY_OK = False

BAR_FREQUENCY = "300s"  # 5 分钟
BAR_COUNT = 40  # 滑窗长度：MA20 + 死叉判定至少需要 21 根，留余量
DAILY_MA = 30  # 日线过滤均线
FAST_MA = 5  # 5 分钟快线（买金叉/卖死叉都用它）
MID_MA = 10  # 买入金叉慢线
SLOW_MA = 20  # 卖出死叉慢线
DAILY_LOOKBACK = DAILY_MA + 10  # 日线取数条数

# 趋势过滤：默认看 5 分钟图的 MA30 是否向上（与买入信号同一张图，避免"日线向上但 5 分钟没向上"的口径错位）
# 想改回日线口径，把 TREND_MA_FREQUENCY 设成 "1d" 即可
TREND_MA = 30
TREND_MA_FREQUENCY = "300s"

# 通达信板块目录默认值（窗体里可改，存在 meta.tdx_dir）
TDX_DIR_DEFAULT = r"D:\TradePrograms\new_tdx\T0002\blocknew"
BUY_LOT = 100  # A 股一手 100 股

SUBSCRIBE_CHUNK = 40  # 分批订阅，避免一次性超出订阅上限
SECURITY_NAME_RETRY_SECONDS = 300  # 名称增量重试间隔：只补缺失、一次最多 SUBSCRIBE_CHUNK 只
PARAM_RELOAD_SECONDS = 30  # 参数热加载间隔
SNAPSHOT_SECONDS = 3  # 持仓快照写库间隔
EQUITY_RECORD_SECONDS = 60  # 每日权益写库节流：同一天持续刷新为最新值
DEATH_CROSS_MIN_PNL = 0.03  # 死叉卖出门槛：|浮盈%| > 3% 才执行，0 表示不设门槛
EVENT_THROTTLE_SECONDS = 120  # 同名事件写库去抖
REENTRY_COOLDOWN_SECONDS = 1800  # 卖出后同标的再买入冷却（秒），防止同一信号来回打单
ENFORCE_T1 = True  # A 股 T+1：当天买入的股数当天不允许卖出（回测同样生效，更贴近实盘）
POSITION_SYNC_GRACE_SECONDS = (
    300  # 成交后柜台持仓可能延迟返回，这段时间内不清理持仓跟踪
)
UI_REFRESH_MS = 3000  # 界面刷新定时器（毫秒）：实时/仿真下每 3 秒刷一次持仓快照

# 最小补丁总开关：环境变量 UI_EXPORT=0 时跳过全部新增的 UI 状态写入，
# 策略行为与打补丁前一致，可一键回退（建表/加列为幂等结构升级，不受此开关影响）。
UI_EXPORT = (os.getenv("UI_EXPORT", "").strip().lower() not in ("0", "false", "off", "no"))
UI_EXPORT_VERSION = "v0.1-ui-patch"
PREV_CLOSE_SNAPSHOT_MAX_GAP_DAYS = 4  # 收盘快照只在最近 4 个自然日内可当昨收，跨长假按缺失处理

# 回测参数（MODE='backtest' 时生效）
BACKTEST_START = "2024-01-01 09:30:00"
BACKTEST_END = "2024-06-28 15:00:00"
BACKTEST_CASH = 1000000
BACKTEST_COMMISSION = 0.0001
BACKTEST_SLIPPAGE = 0.0001


# ==================== 启动辅助 ====================


TOKEN_PLACEHOLDER = "PASTE_YOUR_TOKEN_HERE"


def _is_ascii(text):
    """SDK 底层只接受 ASCII token，非 ASCII 会在 set_token 里抛 UnicodeEncodeError。"""
    try:
        text.encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _extract_value(raw):
    """从文件内容提取一行配置值：跳过注释与空行，兼容 'key=value' 与引号包裹写法。"""
    if not raw:
        return ""
    for line in raw.splitlines():
        line = line.strip().lstrip("﻿")
        if not line or line.startswith("#"):
            continue
        line = line.split("#", 1)[0].strip()  # 行尾注释
        if "=" in line:  # token.local=xxx / GM_TOKEN: xxx
            line = line.rsplit("=", 1)[-1].strip()
        line = line.strip().strip("\"'“”").strip()
        if line:
            return line
    return ""


def load_token():
    """读取 token：环境变量 GM_TOKEN > 同目录 token.local；无效时返回空串并打印原因。"""
    raw = (os.getenv(TOKEN_ENV) or "").lstrip("﻿").strip()
    source = "环境变量 %s" % TOKEN_ENV
    if not raw:
        path = os.path.join(BASE_DIR, TOKEN_FILE)
        source = path
        if not os.path.exists(path):
            return ""
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fp:
            raw = fp.read()

    token = _extract_value(raw)
    if not token:
        print("token 为空：%s 里没有可用的 token 行" % source)
        return ""
    if token == TOKEN_PLACEHOLDER:
        print(
            "token 仍是占位符：请把 %s 里的 %s 替换成真实 token"
            % (source, TOKEN_PLACEHOLDER)
        )
        return ""
    if not _is_ascii(token):
        print(
            "token 含非 ASCII 字符：%s 里只保留一行 token，删掉中文注释或占位说明"
            % source
        )
        return ""
    if any(ch.isspace() for ch in token):
        print("token 中间含空格：%s 里请删除空白字符" % source)
        return ""
    return token


ACCOUNT_PLACEHOLDER = "PASTE_YOUR_ACCOUNT_ID"


def _mask(value):
    """日志里脱敏显示标识，避免整串写进终端输出。"""
    if not value:
        return "-"
    if len(value) <= 8:
        return "****"
    return value[:4] + "****" + value[-4:]


def load_account_id():
    """读取交易账户 ID：环境变量 GM_ACCOUNT_ID > 同目录 account.local。

    账户 ID 取自终端【账户管理】里的资金账户编号；实时模式必填，回测模式不需要。
    """
    raw = (os.getenv(ACCOUNT_ENV) or "").lstrip("﻿").strip()
    source = "环境变量 %s" % ACCOUNT_ENV
    if not raw:
        path = os.path.join(BASE_DIR, ACCOUNT_FILE)
        source = path
        if not os.path.exists(path):
            return ""
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fp:
            raw = fp.read()

    account = _extract_value(raw)
    if not account:
        print("账户 ID 为空：%s 里没有可用的账户行" % source)
        return ""
    if account == ACCOUNT_PLACEHOLDER:
        print(
            "账户 ID 仍是占位符：请把 %s 里的 %s 换成终端【账户管理】中的账户 ID"
            % (source, ACCOUNT_PLACEHOLDER)
        )
        return ""
    if not _is_ascii(account):
        print("账户 ID 含非 ASCII 字符：%s 里只保留一行账户 ID" % source)
        return ""
    if any(ch.isspace() for ch in account):
        print("账户 ID 中间含空格：%s 里请删除空白字符" % source)
        return ""
    return account


def _order_volume(**kwargs):
    """统一下单入口：配置了账户就带 account 参数；SDK 不支持该参数时退回默认账户。"""
    global _ACCOUNT_PARAM_OK
    if ACCOUNT_ID and _ACCOUNT_PARAM_OK:
        try:
            return order_volume(account=ACCOUNT_ID, **kwargs)
        except TypeError as exc:
            if "account" not in str(exc):
                raise
            _ACCOUNT_PARAM_OK = False
            print("当前 SDK 的 order_volume 不接受 account 参数，已退回终端关联账户")
    return order_volume(**kwargs)


def _account_obj(context):
    """取账户对象：配置了账户优先显式指定；取不到（返回 None）再退回默认关联账户。"""
    if ACCOUNT_ID:
        try:
            account = context.account(account_id=ACCOUNT_ID)
            if account is not None:
                return account
        except TypeError:
            pass
        except Exception:
            pass
    try:
        return context.account()
    except Exception:
        return None


BAR_KEYS = (
    "symbol",
    "frequency",
    "open",
    "close",
    "high",
    "low",
    "volume",
    "amount",
    "position",
    "bob",
    "eob",
)
POS_KEYS = (
    "symbol",
    "volume",
    "volume_today",
    "available",
    "available_today",
    "available_now",
    "order_frozen",
    "order_frozen_today",
    "vwap",
    "price",
    "fpnl",
    "fpnl_pct",
)


def _field(obj, key, default=None):
    """通用字段读取：dict 用 get，对象用属性；兼容 get 属性不是函数的包装类型。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except TypeError:
            try:
                return getter(key)
            except Exception:
                pass
        except Exception:
            pass
    try:
        return getattr(obj, key, default)
    except Exception:
        return default


def _to_record(obj, keys=None):
    """把 SDK 返回的 bar / position 统一成普通 dict。

    不同版本/不同 format 下可能是 dict、pandas 行，或带 __getattr__ 的包装对象；
    包装对象的 .get 属性可能是 None，直接 obj.get(...) 会报 'NoneType' object is not callable。
    """
    if isinstance(obj, dict):
        return obj
    for attr in ("to_dict", "_asdict"):
        func = getattr(obj, attr, None)
        if callable(func):
            try:
                data = func()
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    if keys is None:
        try:
            data = dict(vars(obj))
            if data:
                return data
        except Exception:
            pass
        return {}
    data = {}
    for key in keys:
        value = _field(obj, key)
        if value is not None:
            data[key] = value
    return data


def _iter_bars(bars):
    """bars 可能是 list、单个 dict、或单个 bar 对象。"""
    if bars is None:
        return []
    if isinstance(bars, dict):
        return [bars]
    try:
        return list(bars)
    except TypeError:
        return [bars]


def _now(context):
    return context.now


def _today(context):
    return _now(context).strftime("%Y-%m-%d")


def _reset_daily_state(context):
    """跨交易日清掉"今日买入"记录，T+1 约束按自然交易日滚动。"""
    today = _today(context)
    if context.trade_date != today:
        context.trade_date = today
        context.bought_today = {}


def _today_bought(context, symbol):
    """当日买入股数（用于 T+1 扣减）。"""
    record = (context.bought_today or {}).get(symbol)
    if not record or record.get("date") != _today(context):
        return 0
    return int(record.get("volume") or 0)


def _position_today(context, symbol, pos=None):
    """当日买入量（今仓）：优先用持仓接口返回的 volume_today。

    volume_today 由柜台/终端给出，手工买入、程序重启前买入、隔夜滚动的今仓都算在内；
    只有在接口没给该字段（回测或老版本）时，才退回策略自己的成交记录。
    """
    if pos is None:
        pos = _find_position(context, symbol)
    api_today = 0
    if pos and pos.get("volume_today") is not None:
        api_today = int(pos.get("volume_today") or 0)
    manual_today = _today_bought(context, symbol)
    volume = int(
        (pos or {}).get("volume")
        or (context.holdings.get(symbol) or {}).get("volume")
        or 0
    )
    return (
        min(volume, max(api_today, manual_today))
        if volume
        else max(api_today, manual_today)
    )


def _sellable_volume(context, symbol, pos=None):
    """当日可卖股数 = min(可用, 总持仓 - 今仓)。

    今仓来自持仓接口的 volume_today（见 _position_today），因此手工买入、
    修改程序前买入的今仓也能正确扣减；期货 T+0 场景下 available_today 已并入 available。
    """
    if pos is None:
        pos = _find_position(context, symbol)
    if pos:
        volume = int(pos.get("volume") or 0)
        available = int(pos.get("available") or 0)
        frozen = int(pos.get("order_frozen") or 0)
    else:
        holding = context.holdings.get(symbol) or {}
        volume = int(holding.get("volume") or 0)
        available = volume
        frozen = 0

    if available <= 0 and volume > 0:
        available = max(0, volume - frozen)  # 终端未给可用量时按 总持仓 - 冻结 兜底

    if not ENFORCE_T1:
        return max(0, available)
    return max(0, min(available, volume - _position_today(context, symbol, pos)))


def _event(
    context,
    message,
    level="INFO",
    pool="",
    symbol="",
    key=None,
    every=EVENT_THROTTLE_SECONDS,
):
    """事件写库 + 终端日志，按 key 去抖，避免每根 bar 刷屏。"""
    cache_key = key or (level + "|" + pool + "|" + symbol + "|" + message)
    ts = _now(context).timestamp()
    last = context.event_ts.get(cache_key)
    if last is not None and ts - last < every:
        return
    context.event_ts[cache_key] = ts
    context.store.add_event(message, level=level, pool=pool, symbol=symbol)
    try:
        log(
            0 if level == "INFO" else 1,
            "[%s] %s %s %s" % (level, pool, symbol, message),
            source="multi_pool",
        )
    except Exception:
        pass


# ==================== UI 状态上报（最小补丁） ====================
# 新增写入只发生在 init / 盘前准备 / 收盘定格 / 快照四处；on_bar 只做内存赋值。
# 所有新增写入都受 UI_EXPORT 总开关控制，失败只记 write_degraded，不影响交易主流程。


def _ts_text(value):
    """把 datetime / 字符串统一成 'YYYY-MM-DD HH:MM:SS'；None 保持 None。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return value.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)


def _positive_float(value):
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _meta_write(context, values):
    """一次事务写多个 meta 键；UI_EXPORT=0 或失败时返回 False，不抛异常。"""
    if not UI_EXPORT or not values:
        return False
    try:
        context.store.set_meta_many(values)
        return True
    except Exception as exc:
        try:
            context.store.set_meta_many(
                {
                    "write_degraded": {
                        "at": _ts_text(_now(context)),
                        "error": str(exc)[:200],
                    }
                }
            )
        except Exception:
            pass
        return False


def _heartbeat(context):
    """心跳与最后 bar 时间：只读内存变量，不查行情，与快照是否成功无关。"""
    payload = {"heartbeat": _ts_text(_now(context))}
    last_bar = _ts_text(getattr(context, "last_bar_at", None))
    if last_bar:
        payload["last_bar_at"] = last_bar
    _meta_write(context, payload)


def _prev_close_snapshot(context):
    """meta.prev_close_snapshot 结构：

    close_date / close_closes —— 收盘定格快照，供下一交易日作昨收；
    prev_date / prev_closes / prev_sources —— 当日盘前解析结果，供重启后复用（保留复权来源）。
    """
    data = context.store.get_meta("prev_close_snapshot")
    return data if isinstance(data, dict) else {}


def _snapshot_close_for(context, symbol, today):
    """收盘快照兜底：只接受上一交易日（间隔 <= 4 天）的收盘价，跨长假按缺失处理。"""
    snapshot = getattr(context, "close_snapshot", None) or {}
    close_date = str(snapshot.get("date") or "")
    closes = snapshot.get("closes") or {}
    if not close_date or close_date >= today:
        return None
    try:
        gap = (
            datetime.strptime(today, "%Y-%m-%d")
            - datetime.strptime(close_date, "%Y-%m-%d")
        ).days
    except ValueError:
        return None
    if gap < 1 or gap > PREV_CLOSE_SNAPSHOT_MAX_GAP_DAYS:
        return None
    return _positive_float(closes.get(symbol))


def _load_prev_close_cache(context):
    """init 时从 meta 恢复昨收快照与当日已解析的昨收。"""
    snapshot = _prev_close_snapshot(context)
    today = _today(context)
    context.close_snapshot = {
        "date": str(snapshot.get("close_date") or ""),
        "closes": snapshot.get("close_closes") or {},
    }
    context.prev_close_map = {}
    if str(snapshot.get("prev_date") or "") != today:
        return
    closes = snapshot.get("prev_closes") or {}
    sources = snapshot.get("prev_sources") or {}
    for symbol, close in closes.items():
        symbol = str(symbol).upper()
        price = _positive_float(close)
        context.prev_close_map[symbol] = {
            "date": today,
            "close": price,
            "source": (sources.get(symbol) or ("api_adjusted" if price else "missing"))
            if price
            else "missing",
        }


def _resolve_prev_close(context, symbol):
    """取当日复权昨收：盘前解析结果优先，其次上一交易日收盘快照，都没有标 missing。"""
    today = _today(context)
    entry = (getattr(context, "prev_close_map", None) or {}).get(symbol)
    if entry and entry.get("date") == today:
        price = _positive_float(entry.get("close"))
        return price, (entry.get("source") or "api_adjusted") if price else "missing"
    price = _snapshot_close_for(context, symbol, today)
    if price is not None:
        return price, "close_snapshot"
    return None, "missing"


def _history_prev_close(symbol, today):
    """history_n + 前复权取昨收；只取今天之前的最后一根日线，失败返回 None。"""
    try:
        rows = history_n(
            symbol=symbol,
            frequency="1d",
            count=2,
            fields="close,eob",
            adjust=ADJUST_PREV,
            df=False,
        )
    except Exception:
        return None
    price = None
    for raw in _iter_bars(rows):
        record = _to_record(raw, ("close", "eob"))
        eob = _ts_text(record.get("eob")) or ""
        if eob[:10] >= today:
            continue  # 盘前不应有当日 bar；有也跳过，避免把今天当成昨收
        value = _positive_float(record.get("close"))
        if value:
            price = value
    return price


def _fetch_prev_closes(context, symbols, today):
    """批量取复权昨收：current().pre_close 优先，失败逐只退 history_n + ADJUST_PREV。

    两路都取不到时写 null 并标 missing，绝不用成本价顶替。
    """
    resolved = {}
    pending = []
    for start in range(0, len(symbols), SUBSCRIBE_CHUNK):
        batch = symbols[start : start + SUBSCRIBE_CHUNK]
        try:
            ticks = current(symbols=",".join(batch), fields="symbol,pre_close")
        except Exception:
            ticks = None
        for raw in _iter_bars(ticks):
            record = _to_record(raw, ("symbol", "pre_close"))
            symbol = str(record.get("symbol") or "").upper()
            price = _positive_float(record.get("pre_close"))
            if symbol and price:
                resolved[symbol] = {
                    "date": today,
                    "close": price,
                    "source": "api_adjusted",
                }
        for symbol in batch:
            if symbol not in resolved:
                pending.append(symbol)

    for symbol in pending:
        price = _history_prev_close(symbol, today)
        if price:
            resolved[symbol] = {
                "date": today,
                "close": price,
                "source": "api_adjusted",
            }
            continue
        fallback = _snapshot_close_for(context, symbol, today)
        if fallback is not None:
            resolved[symbol] = {
                "date": today,
                "close": fallback,
                "source": "close_snapshot",
            }
        else:
            resolved[symbol] = {"date": today, "close": None, "source": "missing"}
    return resolved


def _write_prev_close_snapshot(context, updates):
    """把盘前解析结果合并进 meta.prev_close_snapshot（保留收盘快照段）。"""
    if not UI_EXPORT or not updates:
        return
    snapshot = _prev_close_snapshot(context)
    snapshot.update(updates)
    _meta_write(context, {"prev_close_snapshot": snapshot})


def _prepare_prev_close(context):
    """盘前 09:15 批量准备复权昨收：当日持仓 + 上一轮快照里的持仓都会覆盖。"""
    if not UI_EXPORT:
        return
    today = _today(context)
    symbols = set(str(s).upper() for s in (context.holdings or {}))
    try:
        for row in context.store.read_positions() or []:
            symbol = str(row.get("symbol") or "").upper()
            if symbol:
                symbols.add(symbol)
    except Exception:
        pass
    symbols = sorted(symbols)
    if not symbols:
        return

    resolved = _fetch_prev_closes(context, symbols, today)
    context.prev_close_map = resolved
    _write_prev_close_snapshot(
        context,
        {
            "prev_date": today,
            "prev_closes": {s: v.get("close") for s, v in resolved.items()},
            "prev_sources": {s: v.get("source") for s, v in resolved.items()},
        },
    )
    missing = [s for s, v in resolved.items() if v.get("source") == "missing"]
    if missing:
        _event(
            context,
            "复权昨收缺失 %d 只（今日盈亏显示—，不按成本价替代）: %s"
            % (len(missing), ",".join(missing[:10])),
            level="WARN",
            key="prev-close-miss",
            every=0,
        )
    else:
        _event(
            context,
            "复权昨收已准备 %d 只" % len(resolved),
            key="prev-close",
            every=0,
        )


# ==================== 股票名称缓存 ====================


def _name_symbols(context):
    """盘前需要名称的标的：池成分 ∪ 内存持仓 ∪ 库内持仓。"""
    symbols = set(str(s).upper() for s in (context.symbol_pool or {}))
    symbols.update(str(s).upper() for s in (context.holdings or {}))
    try:
        for row in context.store.read_positions() or []:
            symbol = str(row.get("symbol") or "").upper()
            if symbol:
                symbols.add(symbol)
    except Exception:
        pass
    return sorted(s for s in symbols if s)


def _query_security_names(batch):
    """单批取证券名称：新接口优先，老接口兜底。

    顺序：get_instruments → get_instrumentinfos → get_symbol_infos(1010, ...)。
    只由启动补齐/盘前刷新/定时器增量重试调用；接口不可用或返回空时返回 {}，
    不抛异常、不影响盘前其它步骤。
    """
    symbols = ",".join(batch)
    for func_name in ("get_instruments", "get_instrumentinfos"):
        func = globals().get(func_name)
        if not callable(func):
            continue
        try:
            rows = func(
                symbols=symbols,
                fields="symbol,sec_name",
                skip_suspended=False,
                skip_st=False,
                df=False,
            )
        except TypeError:
            # 老版本签名没有 skip_suspended / skip_st
            try:
                rows = func(symbols=symbols, fields="symbol,sec_name", df=False)
            except Exception:
                continue
        except Exception:
            continue
        names = security_names.normalize_records(rows)
        if names:
            return names

    # 公版/新版通用数据接口：sec_type1=1010 股票，返回全部字段（含 sec_name）
    func = globals().get("get_symbol_infos")
    if callable(func):
        try:
            rows = func(1010, symbols=symbols, df=False)
        except Exception:
            rows = None
        names = security_names.normalize_records(rows)
        if names:
            return names
    return {}


def _fetch_security_names(symbols):
    """分批批量取名称；单批失败只丢该批，不重试逐只接口。"""
    names = {}
    for start in range(0, len(symbols), SUBSCRIBE_CHUNK):
        names.update(_query_security_names(symbols[start : start + SUBSCRIBE_CHUNK]))
    return names


def _prepare_security_names(context, only_missing=False, limit=0):
    """批量刷新证券名称，写入 meta.security_names；失败跳过、不抛异常。

    调用时机（都不在 on_bar 主流程里）：

    * 策略启动 init：一次性补齐当前池成分/持仓的名称；
    * 每日 09:15 pre_open_prepare：池成分覆盖后整批重刷；
    * ui_refresh 定时器：``only_missing=True`` 增量重试，只补缓存里没有的，
      单次最多 ``limit`` 只（默认一批 40 只），失败下一轮再来。

    接口不可用或返回空时保留旧缓存，页面继续显示“代码（未同步）”。
    返回本次新同步到的名称数量。
    """
    if not UI_EXPORT:
        return 0
    symbols = _name_symbols(context)
    if not symbols:
        return 0

    cached = security_names.names_from_meta(
        context.store.get_meta(security_names.META_KEY)
    )
    targets = [s for s in symbols if s not in cached] if only_missing else symbols
    if limit and len(targets) > limit:
        targets = targets[:limit]
    if not targets:
        return 0

    updates = _fetch_security_names(targets)
    if not updates:
        _event(
            context,
            "证券名称同步失败（行情接口不可用或无返回），沿用缓存；"
            "页面缺失的名称显示“代码（未同步）”，稍后自动重试",
            level="WARN",
            key="names-fail",
            every=SECURITY_NAME_RETRY_SECONDS * 6,
        )
        return 0

    payload = security_names.build_meta(
        symbols,
        cached,
        updates,
        _today(context),
        _ts_text(_now(context)),
    )
    _meta_write(context, {security_names.META_KEY: payload})

    missing = [s for s in symbols if s not in payload["names"]]
    _event(
        context,
        "证券名称已同步 %d 只（缓存共 %d 只）"
        % (len(updates), len(payload["names"])),
        key="names",
        every=0,
    )
    if missing:
        _event(
            context,
            "仍有 %d 只取不到名称（页面显示未同步，稍后自动重试）: %s"
            % (len(missing), ",".join(missing[:10])),
            level="WARN",
            key="names-missing",
            every=EVENT_THROTTLE_SECONDS,
        )
    return len(updates)


def _maybe_retry_security_names(context):
    """定时器里的名称增量重试：有缺失才查，按 SECURITY_NAME_RETRY_SECONDS 节流。

    单次最多一批；接口抖动只影响本轮，异常全部吞掉，绝不影响交易主流程。
    """
    if not UI_EXPORT:
        return
    now_ts = _now(context).timestamp()
    if now_ts - getattr(context, "names_retry_at", 0.0) < SECURITY_NAME_RETRY_SECONDS:
        return
    context.names_retry_at = now_ts
    try:
        _prepare_security_names(
            context, only_missing=True, limit=SUBSCRIBE_CHUNK
        )
    except Exception as exc:
        _event(
            context,
            "证券名称增量重试失败（本轮跳过）: %s" % exc,
            level="WARN",
            key="names-retry-err",
            every=SECURITY_NAME_RETRY_SECONDS * 6,
        )


def _capture_close_snapshot(context):
    """收盘定格时把各持仓最新价落成下一交易日的昨收快照（只用内存最新价，不查行情）。"""
    closes = {}
    for symbol, holding in (context.holdings or {}).items():
        price = _positive_float((holding or {}).get("last_price"))
        if price:
            closes[str(symbol).upper()] = round(price, 3)
    if not closes:
        return {}
    today = _today(context)
    context.close_snapshot = {"date": today, "closes": closes}
    return {"close_date": today, "close_closes": closes}


def _restore_equity_close(context):
    """重启后从 meta.equity_close 恢复“今日已定格”状态，避免重复写入或覆盖。"""
    if not UI_EXPORT:
        return
    info = context.store.get_meta("equity_close")
    if isinstance(info, dict) and str(info.get("date") or "") == _today(context):
        context.equity_closed_date = _today(context)


# ==================== 参数与标的池 ====================


def _load_params(context, force=False):
    """从 DB 读取池参数；有变化时打印并刷新池成分数量。"""
    now_ts = _now(context).timestamp()
    if not force and now_ts - context.last_param_reload < PARAM_RELOAD_SECONDS:
        return
    context.last_param_reload = now_ts

    pools = context.store.load_pools()
    new_cfgs = {}
    for row in pools:
        try:
            new_cfgs[row["pool_name"]] = {
                "max_symbols": int(row["max_symbols"]),
                "buy_amount": float(row["buy_amount"]),
                "take_profit": float(row["take_profit"]),
                "stop_loss": float(row["stop_loss"]),
                "trail_trigger": float(row.get("trail_trigger") or 0),
                "trail_drawdown": float(row.get("trail_drawdown") or 0),
                "blk_file": (row.get("blk_file") or "").strip(),
            }
        except (TypeError, ValueError):
            _event(
                context,
                "池参数格式错误，已跳过: %s" % row,
                level="ERROR",
                pool=str(row),
            )

    if force or new_cfgs != context.pool_cfgs:
        added = [p for p in new_cfgs if p not in context.pool_cfgs]
        removed = [p for p in context.pool_cfgs if p not in new_cfgs]
        changed = [
            p
            for p in new_cfgs
            if p in context.pool_cfgs and new_cfgs[p] != context.pool_cfgs[p]
        ]
        context.pool_cfgs = new_cfgs
        if added or removed or changed:
            _event(
                context,
                "参数已加载: 新增 %s / 删除 %s / 修改 %s"
                % (added or "无", removed or "无", changed or "无"),
                key="params",
                # 增删池属于结构性变化，跳过去抖，保证事件日志里一定能看到
                every=0 if (added or removed) else EVENT_THROTTLE_SECONDS,
            )
            context.universe_dirty = True

    # 池名快照给窗体展示
    context.store.set_meta("pool_names", sorted(new_cfgs.keys()))


def _load_universe(context, force=False):
    """读取各池成分并建立 symbol -> pool 映射（同一代码多池时按池名排序取第一个）。"""
    if not context.pool_cfgs:
        return
    pool_symbols = {}
    symbol_pool = {}
    sizes = {}
    for pool_name in sorted(context.pool_cfgs.keys()):
        try:
            symbols = universe_get_symbols(universe_name=pool_name)
        except Exception as exc:
            _event(
                context,
                "读取标的池失败: %s" % exc,
                level="ERROR",
                pool=pool_name,
                key="univ|" + pool_name,
            )
            continue

        if symbols is None:
            _event(
                context,
                "标的池不存在，请在终端【交易工具】-【标的池】创建或改名",
                level="WARN",
                pool=pool_name,
                key="univ-miss|" + pool_name,
            )
            continue

        cleaned = []
        seen = set()
        for item in symbols:
            sym = str(item).strip().upper()
            if sym and sym not in seen:
                seen.add(sym)
                cleaned.append(sym)

        if not cleaned:
            _event(
                context,
                "标的池为空，跳过",
                level="WARN",
                pool=pool_name,
                key="univ-empty|" + pool_name,
            )
            continue

        pool_symbols[pool_name] = cleaned
        sizes[pool_name] = len(cleaned)
        for sym in cleaned:
            if sym not in symbol_pool:
                symbol_pool[sym] = pool_name

    for sym, pool_name in (getattr(context, "manual_pool_map", {}) or {}).items():
        if sym not in symbol_pool and pool_name in context.pool_cfgs:
            symbol_pool[sym] = pool_name
    context.pool_symbols = pool_symbols
    context.symbol_pool = symbol_pool
    context.store.set_meta("pool_sizes", sizes)

    if force:
        _event(context, "标的池加载完成: %s" % sizes, key="univ-load")
    return pool_symbols


def _subscribe_symbols(context, symbols, pool_name=""):
    """分批订阅 5 分钟 bar；单批失败不影响其余批次。"""
    for start in range(0, len(symbols), SUBSCRIBE_CHUNK):
        batch = symbols[start : start + SUBSCRIBE_CHUNK]
        try:
            subscribe(
                symbols=",".join(batch),
                frequency=BAR_FREQUENCY,
                count=BAR_COUNT,
                wait_group=True,
                wait_group_timeout="10s",
            )
            context.subscribed.update(batch)
        except Exception as exc:
            _event(
                context,
                "订阅失败（批次 %d 个标的）: %s" % (len(batch), exc),
                level="ERROR",
                pool=pool_name,
                key="sub-fail|" + str(start),
            )


def _refresh_universe_after_subscribe(context):
    """池子被手工改动后，把新增标的补订阅（已退出的不主动退订，避免影响持仓）。"""
    all_symbols = sorted(set(context.symbol_pool.keys()) | set(context.holdings.keys()))
    new_symbols = [s for s in all_symbols if s not in context.subscribed]
    if new_symbols:
        _subscribe_symbols(context, new_symbols)
        _event(
            context,
            "补订阅新增标的 %d 个: %s" % (len(new_symbols), ",".join(new_symbols[:10])),
            key="sub-new",
        )


def _ensure_holdings_subscribed(context):
    """持仓必须有 bar 才会被判卖：池外接管的持仓不在标的池里，要单独订阅。

    漏了这一步的后果：止盈止损价算好了、控制台也显示，但收不到 bar，
    `_try_exit` 永远不执行，亏损一路放大（2026-12-14 事故）。
    """
    missing = sorted(s for s in context.holdings if s not in context.subscribed)
    if not missing:
        return 0
    _subscribe_symbols(context, missing)
    still = [s for s in missing if s not in context.subscribed]
    if still:
        _event(
            context,
            "持仓补订阅失败 %d 只（可能超出订阅上限）: %s"
            % (len(still), ",".join(still[:10])),
            level="WARN",
            key="sub-holdings",
        )
    else:
        _event(
            context,
            "持仓补订阅 %d 只（池外持仓也要有 bar 才判卖出）: %s"
            % (len(missing), ",".join(missing[:10])),
            key="sub-holdings-ok",
            every=0,
        )
    return len(missing)


def _tdx_dir(context):
    """通达信板块目录：优先取窗体保存的 meta，其次用默认路径。"""
    saved = (context.store.get_meta("tdx_dir") or "").strip()
    return saved or TDX_DIR_DEFAULT


def _sync_universe_from_tdx(context, reason="盘前"):
    """按配置从通达信 .blk 读取成分，并覆盖写入对应标的池。"""
    tdx_dir = _tdx_dir(context)
    if not os.path.isdir(tdx_dir):
        _event(
            context,
            "通达信板块目录不存在，跳过同步: %s（可在控制台选择目录）" % tdx_dir,
            level="WARN",
            key="tdx-dir",
            every=0,
        )
        return 0

    updated = []
    for pool_name in sorted(context.pool_cfgs.keys()):
        cfg = context.pool_cfgs[pool_name]
        blk_file = (cfg.get("blk_file") or "").strip() or (pool_name + ".blk")
        path = resolve_blk_path(tdx_dir, blk_file)
        if not path:
            _event(
                context,
                "未找到板块文件 %s，保留原成分" % blk_file,
                level="WARN",
                pool=pool_name,
                key="tdx-miss|" + pool_name,
                every=0,
            )
            continue
        try:
            symbols, skipped = read_blk_file(path)
        except Exception as exc:
            _event(
                context,
                "读取板块文件失败: %s" % exc,
                level="ERROR",
                pool=pool_name,
                key="tdx-err|" + pool_name,
                every=0,
            )
            continue
        if not symbols:
            _event(
                context,
                "板块文件里没有有效股票代码，保留原成分",
                level="WARN",
                pool=pool_name,
                key="tdx-empty|" + pool_name,
                every=0,
            )
            continue
        existed = universe_get_symbols(universe_name=pool_name) is not None
        try:
            universe_set(universe_name=pool_name, universe_symbols=symbols)
        except Exception as exc:
            _event(
                context,
                "写入标的池失败: %s" % exc,
                level="ERROR",
                pool=pool_name,
                key="tdx-set|" + pool_name,
                every=0,
            )
            continue
        updated.append(pool_name)
        expected = pool_name + ".blk"
        if os.path.basename(path).lower() != expected.lower():
            _event(
                context,
                "池 %s 用的板块文件是 %s（不是 %s），请确认是否配错；盘前会用该文件覆盖池成分"
                % (pool_name, os.path.basename(path), expected),
                level="WARN",
                pool=pool_name,
                key="tdx-name|" + pool_name,
                every=0,
            )
        if not existed:
            _event(
                context,
                "已在终端新建标的池 %s（%d 只）" % (pool_name, len(symbols)),
                pool=pool_name,
                key="tdx-created|" + pool_name,
                every=0,
            )
        _event(
            context,
            "%s同步 %s <- %s：%d 只%s"
            % (
                reason,
                pool_name,
                os.path.basename(path),
                len(symbols),
                "（跳过 %d 行）" % skipped if skipped else "",
            ),
            pool=pool_name,
            key="tdx-sync|" + pool_name,
            every=0,
        )

    if updated:
        manual = dict(getattr(context, "manual_pool_map", {}) or {})
        kept = {sym: pool for sym, pool in manual.items() if pool not in updated}
        if len(kept) != len(manual):
            context.manual_pool_map = kept
            context.store.set_meta("manual_pool_map", kept)
        context.store.set_meta(
            "tdx_last_sync", _now(context).strftime("%Y-%m-%d %H:%M:%S")
        )
        _load_universe(context, force=True)
        _rebuild_holdings_from_positions(context)
        _refresh_universe_after_subscribe(context)
        context.universe_dirty = False
    return len(updated)


def _maybe_handle_tdx_request(context):
    """控制台点"立即同步"时写入 meta.tdx_sync_request，这里轮询执行。"""
    try:
        request = float(context.store.get_meta("tdx_sync_request") or 0)
    except (TypeError, ValueError):
        return
    done = float(getattr(context, "tdx_sync_done", 0) or 0)
    if request > done:
        context.tdx_sync_done = request
        _load_params(context, force=True)  # 先把刚新增的池读进来，再同步
        _sync_universe_from_tdx(context, reason="界面触发")


def _maybe_handle_pool_add(context):
    """控制台"加入标的池"写入 meta.pool_add_request，这里合并进现有成分并写回终端。"""
    request = context.store.get_meta("pool_add_request") or {}
    if not isinstance(request, dict):
        return
    try:
        stamp = float(request.get("ts") or 0)
    except (TypeError, ValueError):
        return
    done = float(getattr(context, "pool_add_done", 0) or 0)
    if stamp <= done:
        return
    context.pool_add_done = stamp

    pool = (request.get("pool") or "").strip()
    symbols = [
        str(s).strip().upper() for s in (request.get("symbols") or []) if str(s).strip()
    ]
    if not pool or not symbols:
        return

    _load_params(context, force=True)
    if pool not in context.pool_cfgs:
        _event(
            context,
            "目标池 %s 不在参数表里，忽略本次加池" % pool,
            level="WARN",
            key="pool-add-miss",
            every=0,
        )
        return

    current = universe_get_symbols(universe_name=pool) or []
    merged = [str(s).upper() for s in current]
    added = [s for s in symbols if s not in merged]
    if not added:
        _event(
            context,
            "所选股票都已在池 %s 中，无需新增" % pool,
            pool=pool,
            key="pool-add-noop",
            every=0,
        )
        return

    merged.extend(added)
    universe_set(universe_name=pool, universe_symbols=merged)
    _load_universe(context, force=True)
    _refresh_universe_after_subscribe(context)
    context.universe_dirty = False
    manual = dict(getattr(context, "manual_pool_map", {}) or {})
    for sym in added:
        manual[sym] = pool
        context.symbol_pool[sym] = pool  # 即使池成分暂时读不到，归属也能显示
        if sym in context.holdings:
            context.holdings[sym]["pool"] = pool
    context.manual_pool_map = manual
    context.store.set_meta("manual_pool_map", manual)
    _rebuild_holdings_from_positions(context)  # 刚加入池的持仓立刻按该池参数接管
    _snapshot(context, force=True)  # 让控制台 3 秒内看到池列变化

    _event(
        context,
        "手动加入 %s：新增 %d 只（池内共 %d 只）: %s"
        % (pool, len(added), len(merged), ",".join(added[:10])),
        pool=pool,
        key="pool-add",
        every=0,
    )


# ==================== 池配置请求（CLI / 脚本） ====================


def _pool_blk_note(context, pool, added=(), removed=()):
    """把成分变更回写通达信 .blk，避免次日盘前同步被旧文件覆盖。"""
    cfg = context.pool_cfgs.get(pool) or {}
    blk_file = (cfg.get("blk_file") or "").strip() or (pool + ".blk")
    path = resolve_blk_path(_tdx_dir(context), blk_file)
    if not path:
        return "未找到板块文件 %s，本次只在终端生效，次日盘前同步会被覆盖" % blk_file
    try:
        parts = []
        if added:
            added_n, skipped_n = append_symbols(path, added)
            parts.append("新增 %d、跳过 %d" % (added_n, skipped_n))
        if removed:
            removed_n = remove_symbols(path, removed)
            parts.append("删除 %d" % removed_n)
    except Exception as exc:
        return "写入 %s 失败: %s" % (os.path.basename(path), exc)
    return "%s %s" % (os.path.basename(path), "、".join(parts) or "无变化")


def _apply_pool_update(context, pools, request):
    """update：改参数 / 重命名 / 新建；参数表与内存同时刷新。"""
    pool = request["pool"]
    new_name = request.get("new_name") or ""
    existing = pools.get(pool)
    if existing is None and not request.get("allow_create"):
        raise ValueError("池 %s 不在参数表里；新建请加 --create" % pool)
    if new_name and new_name in pools:
        raise ValueError("目标池名 %s 已存在" % new_name)

    params = pool_ops.merge_params(existing, request.get("params") or {})
    if new_name and not request.get("params", {}).get("blk_file"):
        # 重命名但没指定新板块文件：显式沿用旧文件名，避免盘前找不到 <新池名>.blk
        old_blk = (existing or {}).get("blk_file") or ""
        params["blk_file"] = old_blk or (pool + ".blk")

    if new_name:
        symbols = None
        try:
            symbols = universe_get_symbols(universe_name=pool)
        except Exception:
            symbols = None
        row = dict(params)
        row["pool_name"] = new_name
        context.store.upsert_pool(row)
        try:
            if symbols:
                universe_set(universe_name=new_name, universe_symbols=list(symbols))
        except Exception:
            # 终端写入失败时回滚刚建的新参数行，避免留下一个空壳池
            context.store.delete_pool(new_name)
            raise
        context.store.delete_pool(pool)

        manual = dict(getattr(context, "manual_pool_map", {}) or {})
        if manual:
            for sym, owner in list(manual.items()):
                if owner == pool:
                    manual[sym] = new_name
            context.manual_pool_map = manual
            context.store.set_meta("manual_pool_map", manual)
        for holding in (context.holdings or {}).values():
            if (holding or {}).get("pool") == pool:
                holding["pool"] = new_name
        if not symbols:
            note = "旧池成分读取为空，新池将在下次盘前按 %s 同步" % params["blk_file"]
        else:
            note = "已复制 %d 只成分到新池名" % len(symbols)
        message = "池 %s 已重命名为 %s（参数沿用，%s）" % (pool, new_name, note)
    else:
        row = dict(params)
        row["pool_name"] = pool
        context.store.upsert_pool(row)
        message = "池 %s 参数已更新" % pool

    _load_params(context, force=True)
    if new_name:
        _load_universe(context, force=True)
        _refresh_universe_after_subscribe(context)
    context.universe_dirty = False
    _snapshot(context, force=True)
    _event(
        context,
        message + "；策略已重新加载参数（下一轮 on_bar 使用新参数）",
        pool=new_name or pool,
        key="pool-update",
        every=0,
    )
    return {
        "status": "ok",
        "action": "update",
        "pool": new_name or pool,
        "message": message,
    }


def _apply_pool_add(context, pools, request):
    """add：把代码合并进终端标的池，并回写 .blk。"""
    pool = request["pool"]
    if pool not in pools:
        raise ValueError("池 %s 不在参数表里；请先 update --create" % pool)

    try:
        current = universe_get_symbols(universe_name=pool)
    except Exception as exc:
        raise ValueError("读取池 %s 成分失败: %s" % (pool, exc))
    current = [str(s).strip().upper() for s in (current or []) if str(s).strip()]
    added = [s for s in request["symbols"] if s not in current]
    if not added:
        return {
            "status": "ok",
            "action": "add",
            "pool": pool,
            "message": "所选代码都已在池 %s 中" % pool,
        }

    merged = current + added
    universe_set(universe_name=pool, universe_symbols=merged)
    note = _pool_blk_note(context, pool, added=added)

    manual = dict(getattr(context, "manual_pool_map", {}) or {})
    for symbol in added:
        manual[symbol] = pool
        context.symbol_pool[symbol] = pool  # 池成分暂时读不到时也能显示归属
        if symbol in context.holdings:
            context.holdings[symbol]["pool"] = pool
    context.manual_pool_map = manual
    context.store.set_meta("manual_pool_map", manual)
    _load_universe(context, force=True)
    _refresh_universe_after_subscribe(context)
    context.universe_dirty = False
    _rebuild_holdings_from_positions(context)  # 已持仓的立刻按该池参数接管
    _snapshot(context, force=True)

    message = "池 %s 新增 %d 只（池内共 %d 只）: %s；%s" % (
        pool,
        len(added),
        len(merged),
        ",".join(added[:10]),
        note,
    )
    _event(context, message, pool=pool, key="pool-add-cli", every=0)
    return {"status": "ok", "action": "add", "pool": pool, "message": message}


def _apply_pool_remove(context, pools, request):
    """remove：从终端标的池剔除代码，并回写 .blk；已持仓不强制平仓。"""
    pool = request["pool"]
    if pool not in pools:
        raise ValueError("池 %s 不在参数表里" % pool)

    try:
        current = universe_get_symbols(universe_name=pool)
    except Exception as exc:
        raise ValueError("读取池 %s 成分失败: %s" % (pool, exc))
    current = [str(s).strip().upper() for s in (current or []) if str(s).strip()]
    removed = [s for s in request["symbols"] if s in current]
    if not removed:
        return {
            "status": "ok",
            "action": "remove",
            "pool": pool,
            "message": "所选代码都不在池 %s 中" % pool,
        }

    remaining = [s for s in current if s not in request["symbols"]]
    universe_set(universe_name=pool, universe_symbols=remaining)
    note = _pool_blk_note(context, pool, removed=removed)

    manual = dict(getattr(context, "manual_pool_map", {}) or {})
    changed = False
    for symbol in removed:
        if manual.get(symbol) == pool:
            manual.pop(symbol, None)
            changed = True
    if changed:
        context.manual_pool_map = manual
        context.store.set_meta("manual_pool_map", manual)
    _load_universe(context, force=True)
    context.universe_dirty = False
    _snapshot(context, force=True)

    held = [s for s in removed if s in context.holdings]
    message = "池 %s 移除 %d 只（剩余 %d 只）: %s；%s" % (
        pool,
        len(removed),
        len(remaining),
        ",".join(removed[:10]),
        note,
    )
    if held:
        message += "。已持仓的 %s 不再新开仓，仍按买入时止盈止损和死叉管理" % ",".join(
            held[:10]
        )
    _event(context, message, pool=pool, key="pool-remove-cli", every=0)
    return {"status": "ok", "action": "remove", "pool": pool, "message": message}


def _apply_pool_request(context, request):
    """执行一条池配置请求；异常转成 error 结果，不打断定时器。"""
    try:
        normalized = pool_ops.validate_request(request)
    except Exception as exc:
        _event(
            context,
            "池配置请求无效: %s" % exc,
            level="ERROR",
            key="pool-req-bad",
            every=0,
        )
        return {
            "status": "error",
            "action": str(request.get("action") or ""),
            "pool": str(request.get("pool") or ""),
            "message": str(exc),
        }

    action = normalized["action"]
    pool = normalized["pool"]
    pools = {row["pool_name"]: row for row in context.store.load_pools()}
    try:
        if action == "update":
            return _apply_pool_update(context, pools, normalized)
        if action == "add":
            return _apply_pool_add(context, pools, normalized)
        return _apply_pool_remove(context, pools, normalized)
    except Exception as exc:
        _event(
            context,
            "池配置执行失败（%s %s）: %s" % (action, pool, exc),
            level="ERROR",
            pool=pool,
            key="pool-req-err|" + pool,
            every=0,
        )
        return {"status": "error", "action": action, "pool": pool, "message": str(exc)}


def _maybe_handle_pool_request(context):
    """CLI/脚本写 meta.pool_request，策略在这里统一执行并回写结果。"""
    request = context.store.get_meta(pool_ops.REQUEST_KEY) or {}
    if not isinstance(request, dict):
        return
    try:
        stamp = float(request.get("ts") or 0)
    except (TypeError, ValueError):
        return
    done = float(getattr(context, "pool_request_done", 0) or 0)
    if stamp <= done:
        return
    context.pool_request_done = stamp

    result = _apply_pool_request(context, request)
    result["ts"] = stamp
    result["at"] = _ts_text(_now(context))
    try:
        context.store.set_meta(pool_ops.RESULT_KEY, result)
    except Exception:
        pass


# ==================== 行情工具 ====================



def _bar_closes(context, symbol):
    """取 5 分钟滑窗收盘价（升序）。"""
    try:
        rows = context.data(symbol=symbol, frequency=BAR_FREQUENCY, count=BAR_COUNT)
    except Exception as exc:
        _event(
            context,
            "读取滑窗数据失败: %s" % exc,
            level="ERROR",
            symbol=symbol,
            key="data|" + symbol,
        )
        return []
    return to_closes(rows)


def _ma_pair(closes):
    """返回 (MA5, MA20) 当前值，写进卖出原因便于与行情图核对；数据不足返回 (None, None)。"""
    return sma(closes, FAST_MA), sma(closes, SLOW_MA)


def _exit_prices(cost, cfg):
    """按池参数算止盈/止损价；参数为 0 或缺失时返回 None（=不启用）。

    绝不能退化成 cost 本身：那会让任何一点价格偏离都判成止盈/止损。
    历史事故：池参数尚未加载/未配置时恢复持仓，tp=sl=成本，开盘首根 bar 连发卖单。
    """
    if cost is None or float(cost) <= 0:
        return None, None
    cfg = cfg or {}
    tp_pct = float(cfg.get("take_profit") or 0)
    sl_pct = float(cfg.get("stop_loss") or 0)
    tp = round(float(cost) * (1 + tp_pct), 3) if tp_pct > 0 else None
    sl = round(float(cost) * (1 - sl_pct), 3) if sl_pct > 0 else None
    return tp, sl


# 买入事件里的价位："...，止盈 20.552 / 止损 18.269）"
BUY_EVENT_PRICE_RE = re.compile(
    r"止盈\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*止损\s*([0-9]+(?:\.[0-9]+)?)"
)


def _buy_pool_and_prices(context, symbol):
    """按成交/事件记录反推"买入时的池与止盈止损价"。

    返回 (pool, tp_price, sl_price, source)；查不到买入成交（手动买入）时 pool 为空。
    价位优先取买入事件里记的止盈/止损（= 买入当时参数算出的价位），
    取不到再退回该池**当前**参数；池已删除则价位为空，只按死叉管理。
    """
    store = getattr(context, "store", None)
    trade = None
    if store is not None and hasattr(store, "last_buy"):
        try:
            trade = store.last_buy(symbol)
        except Exception:
            trade = None
    if not trade:
        return "", None, None, ""
    pool = str(trade.get("pool") or "").strip()
    event = None
    if hasattr(store, "last_buy_event"):
        try:
            event = store.last_buy_event(symbol)
        except Exception:
            event = None
    if event:
        matched = BUY_EVENT_PRICE_RE.search(str(event.get("message") or ""))
        if matched:
            return (
                pool,
                float(matched.group(1)),
                float(matched.group(2)),
                "买入时价位",
            )
    tp, sl = _exit_prices(
        float(trade.get("price") or 0), context.pool_cfgs.get(pool, {})
    )
    return pool, tp, sl, "买入时所属池的当前参数"


def _trend_label():
    return "5分钟" if TREND_MA_FREQUENCY == BAR_FREQUENCY else "日线"


def _trend_ma_up(context, symbol):
    """趋势过滤：MA(TREND_MA) 是否向上。

    默认用 5 分钟图（与信号同图），此时直接读订阅滑窗，不产生额外取数；
    TREND_MA_FREQUENCY 设为 '1d' 时走日线，按交易日缓存避免每根 bar 都请求。
    """
    if TREND_MA_FREQUENCY == BAR_FREQUENCY:
        closes = _bar_closes(context, symbol)
        if len(closes) < TREND_MA + 1:
            _event(
                context,
                "%s数据不足 %d 根（实际 %d），视为不满足趋势条件"
                % (_trend_label(), TREND_MA + 1, len(closes)),
                level="WARN",
                symbol=symbol,
                key="trend-short|" + symbol,
            )
            return False
        return is_ma_rising(closes, TREND_MA)

    today = _now(context).strftime("%Y-%m-%d")
    cached = context.daily_cache.get(symbol)
    if cached and cached["date"] == today:
        return cached["up"]

    up = False
    try:
        rows = history_n(
            symbol=symbol,
            frequency=TREND_MA_FREQUENCY,
            count=max(DAILY_LOOKBACK, TREND_MA + 10),
            fields="close,eob",
            df=False,
        )
        closes = to_closes(rows)
        if len(closes) >= TREND_MA + 1:
            up = is_ma_rising(closes, TREND_MA)
        else:
            _event(
                context,
                "%s数据不足 %d 根（实际 %d），视为不满足趋势条件"
                % (_trend_label(), TREND_MA + 1, len(closes)),
                level="WARN",
                symbol=symbol,
                key="trend-short|" + symbol,
            )
    except Exception as exc:
        _event(
            context,
            "趋势均线数据查询失败: %s" % exc,
            level="ERROR",
            symbol=symbol,
            key="trend-err|" + symbol,
        )

    context.daily_cache[symbol] = {"date": today, "up": up}
    return up


# ==================== 持仓与账户 ====================


def _positions(context):
    """持仓：优先终端直查 get_position（最新数据），其次 context 缓存的账户对象。

    同时记录 _POSITION_QUERY_OK：查询成功但结果为空，说明账户确实没有持仓；
    查询失败则为 False，此时不能据此清理持仓跟踪。
    """
    global _POSITION_QUERY_OK
    func = globals().get("get_position")
    if callable(func):
        try:
            rows = func(account_id=ACCOUNT_ID) if ACCOUNT_ID else func()
            if rows is not None:
                _POSITION_QUERY_OK = True
                converted = [_to_record(r, POS_KEYS) for r in rows]
                return [r for r in converted if r]
        except TypeError:
            pass  # 老版本无 account_id 参数或没有该接口
        except Exception as exc:
            _event(
                context,
                "get_position 查询失败: %s" % exc,
                level="ERROR",
                key="pos-direct-err",
            )

    try:
        account = _account_obj(context)
        if account is not None:
            rows = account.positions() or []
            _POSITION_QUERY_OK = True
            converted = [_to_record(p, POS_KEYS) for p in rows]
            return [r for r in converted if r]
    except Exception as exc:
        _event(context, "查询持仓失败: %s" % exc, level="ERROR", key="pos-err")
    _POSITION_QUERY_OK = False
    return []


def _find_position(context, symbol):
    for pos in _positions(context):
        if str(pos.get("symbol", "")).upper() == symbol:
            return pos
    return None


def _cash(context):
    """资金：优先终端直查 get_cash，其次 context 账户对象。"""
    func = globals().get("get_cash")
    if callable(func):
        try:
            cash = func(account_id=ACCOUNT_ID) if ACCOUNT_ID else func()
            if cash:
                return dict(cash)
        except TypeError:
            pass
        except Exception as exc:
            _event(
                context,
                "get_cash 查询失败: %s" % exc,
                level="ERROR",
                key="cash-direct-err",
            )

    try:
        account = _account_obj(context)
        if account is not None:
            return dict(account.cash or {})
    except Exception:
        pass
    return {}


def _equity_value(cash):
    """账户总权益：优先 nav，缺失则退回 可用资金 + 持仓市值。"""
    nav = float(cash.get("nav") or 0)
    if nav > 0:
        return nav
    return float(cash.get("available") or 0) + float(cash.get("market_value") or 0)


def _record_equity(context, cash=None, force=False):
    """写入当日账户总权益：每个交易日一行，盘中反复覆盖为最新值。

    节流 EQUITY_RECORD_SECONDS；force=True 时立即写（盘前、收盘定格）。
    盈利曲线靠这张表，拿不到资金就不写，避免写入 0 把曲线打歪。
    当日已在 15:05 定格后，非 force 写入直接跳过，不覆盖定格值。
    """
    now_ts = _now(context).timestamp()
    today = _now(context).strftime("%Y-%m-%d")
    if not force and UI_EXPORT and getattr(context, "equity_closed_date", "") == today:
        _event(
            context,
            "今日权益已定格，跳过非 force 覆盖写入",
            key="equity-close-skip",
            every=300,
        )
        return False
    if not force and now_ts - getattr(context, "last_equity", 0.0) < EQUITY_RECORD_SECONDS:
        return False
    if cash is None:
        try:
            cash = _cash(context)
        except Exception:
            cash = {}
    if not cash:
        return False
    nav = _equity_value(cash)
    if nav <= 0:
        return False
    try:
        context.store.upsert_equity(
            today,
            nav,
            cash.get("available"),
            cash.get("market_value"),
        )
        context.last_equity = now_ts
        return True
    except Exception as exc:
        _event(context, "每日权益写入失败: %s" % exc, level="ERROR", key="equity-err")
        return False


def record_equity_close(context):
    """收盘后定格当日权益（15:05 定时任务）。"""
    cash = _cash(context)
    if not _record_equity(context, cash=cash, force=True):
        _event(
            context,
            "收盘定格跳过：未取到有效资金（nav<=0 或资金查询失败）",
            level="WARN",
            key="equity-close-miss",
            every=0,
        )
        return

    today = _now(context).strftime("%Y-%m-%d")
    if UI_EXPORT:
        context.equity_closed_date = today
    nav = _equity_value(cash or {})
    payload = {
        "equity_close": {
            "date": today,
            "nav": nav,
            "available": (cash or {}).get("available"),
            "market_value": (cash or {}).get("market_value"),
            "at": _ts_text(_now(context)),
        }
    }
    if UI_EXPORT:
        snapshot_updates = _capture_close_snapshot(context)
        if snapshot_updates:
            snapshot = _prev_close_snapshot(context)
            snapshot.update(snapshot_updates)
            payload["prev_close_snapshot"] = snapshot
    _meta_write(context, payload)
    _event(
        context,
        "已记录 %s 收盘权益 %.2f" % (today, nav),
        key="equity-close",
        every=0,
    )


def _snapshot(context, force=False):
    """把持仓、浮盈、止盈止损价、账户概览写入 DB，供窗体展示。"""
    now_ts = _now(context).timestamp()
    if not force and now_ts - context.last_snapshot < SNAPSHOT_SECONDS:
        return
    context.last_snapshot = now_ts

    rows = []
    for pos in _positions(context):
        symbol = str(pos.get("symbol", "")).upper()
        holding = context.holdings.get(symbol)
        pool = _resolve_pool(context, symbol)
        volume = int(pos.get("volume") or 0)
        available = int(pos.get("available") or 0)
        sellable = _sellable_volume(context, symbol, pos)
        volume_today = _position_today(context, symbol, pos)
        cost = float(pos.get("vwap") or 0)
        price = float((holding or {}).get("last_price") or 0) or cost
        fpnl = (price - cost) * volume if cost else float(pos.get("fpnl") or 0)
        fpnl_pct = (price / cost - 1) if cost else float(pos.get("fpnl_pct") or 0)
        cfg = context.pool_cfgs.get(pool, {})
        tp_price = (holding or {}).get("tp_price")
        sl_price = (holding or {}).get("sl_price")
        if tp_price is None or sl_price is None:
            calc_tp, calc_sl = _exit_prices(cost, cfg)
            if tp_price is None:
                tp_price = calc_tp
            if sl_price is None:
                sl_price = calc_sl
        prev_close, prev_close_source = (
            _resolve_prev_close(context, symbol) if UI_EXPORT else (None, None)
        )
        rows.append(
            {
                "symbol": symbol,
                "pool": pool,
                "volume": volume,
                "available": available,
                "sellable": sellable,
                "volume_today": volume_today,
                "cost": cost,
                "price": round(price, 3),
                "fpnl": round(fpnl, 2),
                "fpnl_pct": fpnl_pct,
                "tp_price": round(tp_price, 3) if tp_price else 0.0,
                "sl_price": round(sl_price, 3) if sl_price else 0.0,
                "prev_close": prev_close,
                "prev_close_source": prev_close_source,
            }
        )

    try:
        context.store.replace_positions(rows)
        cash = _cash(context)
        if not rows and not cash:
            _event(
                context,
                "取不到持仓与资金：请在终端【策略设置】把该账户关联到策略"
                "（当前账户 %s）" % (_mask(ACCOUNT_ID) or "默认账户"),
                level="WARN",
                key="pos-empty",
            )
        if _positive_float(cash.get("nav")) is not None:
            nav_source = "counter"
        elif (
            _positive_float(cash.get("available")) is not None
            or _positive_float(cash.get("market_value")) is not None
        ):
            nav_source = "fallback"
        else:
            nav_source = "none"
        context.store.save_account(
            nav=cash.get("nav"),
            available=cash.get("available"),
            market_value=cash.get("market_value"),
            nav_source=nav_source if UI_EXPORT else None,
        )
        _record_equity(context, cash=cash)
        snap_ts = _now(context).strftime("%Y-%m-%d %H:%M:%S")
        wrote = False
        if UI_EXPORT and _POSITION_QUERY_OK and cash:
            wrote = _meta_write(
                context, {"last_snapshot": snap_ts, "snapshot_ok_at": snap_ts}
            )
        if not wrote:
            context.store.set_meta("last_snapshot", snap_ts)
        trail_high = {}
        for sym, holding in context.holdings.items():
            peak = float(holding.get("max_price") or 0)
            if peak > 0:
                trail_high[sym] = round(peak, 3)
        if trail_high:
            context.store.set_meta("trail_high", trail_high)
    except Exception as exc:
        _event(context, "状态快照写入失败: %s" % exc, level="ERROR", key="snap-err")

    # 持仓跟踪与账户对齐（清掉已不存在的持仓，避免反复触发卖出）
    if _POSITION_QUERY_OK:
        now_ts = _now(context).timestamp()
        alive = set(r["symbol"] for r in rows)
        for sym in list(context.holdings.keys()):
            holding = context.holdings.get(sym) or {}
            if sym in alive:
                context.seen_position.add(sym)
                context.missing_since.pop(sym, None)
                context.missing_count.pop(sym, None)
                continue

            context.missing_since.setdefault(sym, now_ts)
            context.missing_count[sym] = int(context.missing_count.get(sym) or 0) + 1
            bought_at = float(holding.get("bought_at") or 0)

            # 曾经出现过又消失：多半是手工平仓或本策略卖出成交，连续两次查不到就停止跟踪
            if sym in context.seen_position:
                if context.missing_count.get(sym, 0) >= 2:
                    context.holdings.pop(sym, None)
                    context.missing_since.pop(sym, None)
                    context.missing_count.pop(sym, None)
                    _event(
                        context,
                        "持仓已不在账户中，停止跟踪（手工平仓或已成交）",
                        level="INFO",
                        symbol=sym,
                        key="pos-gone|" + sym,
                        every=0,
                    )
                continue

            # 刚买入但柜台还没回报：给足宽限期再判死
            if (
                now_ts - max(context.missing_since.get(sym, now_ts), bought_at)
                >= POSITION_SYNC_GRACE_SECONDS
            ):
                context.holdings.pop(sym, None)
                context.missing_since.pop(sym, None)
                context.missing_count.pop(sym, None)


def ui_refresh(*args):
    """定时器回调：每 UI_REFRESH_MS 强制刷一次持仓/资金快照。

    定时器只在仿真/实盘生效（回测不支持），所以回测里不会触发；
    这样柜台侧手工平仓、外部成交也能在几秒内反映到控制台。
    """
    context = args[0] if args else _LIVE_CONTEXT
    if context is None:
        return
    try:
        _heartbeat(context)  # 心跳独立于快照成败，每轮先写
        _load_params(
            context
        )  # 内部按 PARAM_RELOAD_SECONDS 节流；新加池不必等下一根 bar
        _snapshot(context, force=True)
        _maybe_handle_tdx_request(context)
        _maybe_handle_pool_request(context)
        _maybe_handle_pool_add(context)
        _ensure_holdings_subscribed(context)
        if getattr(context, "universe_dirty", False):
            _load_universe(context, force=True)
            # 池成分变了，原来没归属的持仓可能已有归属（或反过来）
            _rebuild_holdings_from_positions(context)
            _refresh_universe_after_subscribe(context)
            context.universe_dirty = False
        _maybe_retry_security_names(context)  # 只补缺失名称，节流且单批，不影响主流程
    except Exception as exc:  # 定时器里抛异常会打断后续调度，这里兜住
        _event(
            context, "定时刷新快照失败: %s" % exc, level="ERROR", key="ui-refresh-err"
        )


def _resolve_pool(context, symbol):
    """持仓/成交的池归属：跟踪记录 > 池成分 > 手动加池映射。"""
    holding = context.holdings.get(symbol) or {}
    return (
        holding.get("pool")
        or context.symbol_pool.get(symbol)
        or (getattr(context, "manual_pool_map", {}) or {}).get(symbol)
        or ""
    )


def _pool_held_symbols(context, pool):
    """池内当前持有标的：以账户持仓为准（含手工买入、重启前持仓），查询失败才退回内存跟踪。"""
    # 已下单但柜台尚未回报的仓位，只能靠内存跟踪补上，否则同一批里会连续买超名额
    held = set(
        symbol
        for symbol, holding in context.holdings.items()
        if holding.get("pool") == pool
    )
    if _POSITION_QUERY_OK:
        for pos in _positions(context):
            symbol = str(pos.get("symbol", "")).upper()
            if int(pos.get("volume") or 0) <= 0:
                continue
            owner = context.symbol_pool.get(symbol) or (
                context.holdings.get(symbol) or {}
            ).get("pool")
            if owner == pool:
                held.add(symbol)
    return held


def _rebuild_holdings_from_positions(context):
    """启动/盘前/池成分变动后，从账户持仓恢复跟踪（名额与止盈止损都靠它）。

    池归属优先级：当前池成分（含手动加池映射）> 买入时记录的池。
    - 现属池内：按该池当前参数算止盈止损（参数为 0 视为不启用）。
    - 曾被移出池：按**买入时**的价位接管，不改用当前参数。
    - 查不到买入记录（手动买入/更早仓位）：不接管，提示可加入某个池。
    """
    positions = _positions(context)
    if not positions:
        return 0
    now_ts = _now(context).timestamp()
    saved_high = context.store.get_meta("trail_high", {}) or {}
    manual = getattr(context, "manual_pool_map", {}) or {}
    restored = []
    for pos in positions:
        symbol = str(pos.get("symbol", "")).upper()
        volume = int(pos.get("volume") or 0)
        if volume <= 0 or symbol in context.holdings:
            continue
        cost = float(pos.get("vwap") or 0) or float(pos.get("price") or 0)
        if cost <= 0:
            continue

        pool = context.symbol_pool.get(symbol) or manual.get(symbol) or ""
        if pool:
            tp_price, sl_price = _exit_prices(cost, context.pool_cfgs.get(pool, {}))
        else:
            pool, tp_price, sl_price, source = _buy_pool_and_prices(context, symbol)
            if not pool:
                _event(
                    context,
                    "持仓 %s 既不在标的池、也查不到买入记录（手动买入），不参与卖出；"
                    "需要管理时在窗体里把它加入某个池" % symbol,
                    level="INFO",
                    symbol=symbol,
                    key="hold-manual|" + symbol,
                )
                continue
            _event(
                context,
                "池外持仓 %s 按%s接管（买入时池 %s，止盈 %s / 止损 %s）"
                % (
                    symbol,
                    source,
                    pool,
                    "%.3f" % tp_price if tp_price else "未设",
                    "%.3f" % sl_price if sl_price else "未设",
                ),
                pool=pool,
                symbol=symbol,
                key="hold-outside|" + symbol,
            )
        if tp_price is None and sl_price is None:
            _event(
                context,
                "池 %s 未设置止盈/止损（参数为 0 或缺失），持仓 %s 只按死叉卖出"
                % (pool, symbol),
                level="WARN",
                pool=pool,
                symbol=symbol,
                key="restore-noparam|" + symbol,
            )
        context.holdings[symbol] = {
            "pool": pool,
            "volume": volume,
            "cost": cost,
            "last_price": float(pos.get("price") or 0) or cost,
            "tp_price": tp_price,
            "sl_price": sl_price,
            "bought_at": now_ts - POSITION_SYNC_GRACE_SECONDS,
            "max_price": max(
                float(saved_high.get(symbol) or 0), cost, float(pos.get("price") or 0)
            ),
            "restored": True,
        }
        context.seen_position.add(symbol)
        restored.append(symbol)
    if restored:
        _event(
            context,
            "从账户持仓恢复 %d 只跟踪（计入各池名额）: %s"
            % (len(restored), ",".join(restored[:10])),
            key="holdings-restored",
            every=0,
        )
    _ensure_holdings_subscribed(context)
    return len(restored)


# ==================== 交易 ====================


def _sell(context, symbol, price, reason):
    holding = context.holdings.get(symbol)
    pool = _resolve_pool(context, symbol)
    pos = _find_position(context, symbol)
    volume = _sellable_volume(context, symbol, pos)
    if volume <= 0:
        if pos or holding:
            held = (
                int(pos.get("volume") or 0)
                if pos
                else int((holding or {}).get("volume") or 0)
            )
            _event(
                context,
                "当日买入部分受 T+1 限制，暂无可卖数量（持仓 %d 股，今仓 %d 股）"
                % (held, _today_bought(context, symbol)),
                level="WARN",
                pool=pool,
                symbol=symbol,
                key="t1|" + symbol,
            )
        else:
            context.holdings.pop(symbol, None)
        return False

    try:
        _order_volume(
            symbol=symbol,
            volume=volume,
            side=OrderSide_Sell,
            order_type=OrderType_Market,
            position_effect=PositionEffect_Close,
            price=round(float(price), 3),
        )
    except Exception as exc:
        _event(
            context,
            "卖出委托失败（%s）: %s" % (reason, exc),
            level="ERROR",
            pool=pool,
            symbol=symbol,
            key="sell-err|" + symbol,
        )
        return False

    context.store.add_trade(pool, symbol, "SELL", volume, price, reason)
    _event(
        context,
        "卖出 %d 股 @%.3f（%s）" % (volume, price, reason),
        pool=pool,
        symbol=symbol,
        key="sell|" + symbol,
        every=0,
    )
    context.exit_cooldown[symbol] = _now(context).timestamp() + REENTRY_COOLDOWN_SECONDS
    context.holdings.pop(symbol, None)
    context.last_snapshot = 0.0  # 标记为待刷新
    return True


def _trail_exit(context, symbol, holding, price):
    """回落止盈：盈利曾超过 trail_trigger 后，从最高价回落 trail_drawdown 卖出。

    两个参数任一为 0 时不生效，交由固定止盈/止损/死叉处理。
    """
    cfg = context.pool_cfgs.get(holding.get("pool"), {})
    trigger = float(cfg.get("trail_trigger") or 0)
    drawdown = float(cfg.get("trail_drawdown") or 0)
    if trigger <= 0 or drawdown <= 0:
        return False

    cost = float(holding.get("cost") or 0)
    peak = float(holding.get("max_price") or 0)
    if cost <= 0 or peak <= 0:
        return False
    if peak / cost - 1 < trigger:
        return False  # 还没到触发线，不启用
    if price > peak * (1 - drawdown):
        return False
    return _sell(
        context,
        symbol,
        price,
        "回落止盈（峰值 %.3f，回落 %.2f%%）" % (peak, drawdown * 100),
    )


def _try_exit(context, bar, allow_cross=True):
    """卖出判定。

    allow_cross=False 时只判止盈/止损（首根 bar 用）：
    订阅会回补历史 bar，死叉/回落止盈依赖窗口，首根容易误判；但止盈止损是硬线，
    跌破止损不该因为"还没攒够 K 线"而拖着。
    """
    symbol = str(bar.get("symbol", "")).upper()
    holding = context.holdings.get(symbol)
    if not holding:
        return False

    price = float(bar.get("close") or 0)
    if price <= 0:
        return False
    holding["last_price"] = price
    holding["max_price"] = max(float(holding.get("max_price") or 0), price)
    holding["last_eob"] = bar.get("eob") or holding.get("last_eob")

    tp = holding.get("tp_price")
    sl = holding.get("sl_price")
    cost = float(holding.get("cost") or 0)
    if tp and price >= float(tp):
        return _sell(
            context,
            symbol,
            price,
            "止盈（现价 %.3f ≥ 止盈价 %.3f，成本 %.3f）" % (price, float(tp), cost),
        )
    if sl and price <= float(sl):
        return _sell(
            context,
            symbol,
            price,
            "止损（现价 %.3f ≤ 止损价 %.3f，成本 %.3f）" % (price, float(sl), cost),
        )
    if not allow_cross:
        return False
    if _trail_exit(context, symbol, holding, price):
        return True

    closes = _bar_closes(context, symbol)
    need = SLOW_MA + 2
    if len(closes) < need:
        _event(
            context,
            "死叉判定跳过：滑窗只有 %d 根，至少需要 %d 根" % (len(closes), need),
            level="WARN",
            pool=holding.get("pool"),
            symbol=symbol,
            key="bars-short|" + symbol,
        )
        return False
    if death_cross(closes, FAST_MA, SLOW_MA):
        pnl_pct = (price / cost - 1.0) if cost else 0.0
        # 加 1e-9 容差：10.3/10.0-1 这类浮点误差不应把“恰好 3%”判成越界
        if DEATH_CROSS_MIN_PNL > 0 and abs(pnl_pct) <= DEATH_CROSS_MIN_PNL + 1e-9:
            # 浮盈/浮亏都在 ±3% 以内：震荡噪声，死叉不卖，继续持有
            _event(
                context,
                "死叉出现，但浮盈 %+.2f%% 未越过 ±%.0f%% 门槛，暂不卖出（继续持有）"
                % (pnl_pct * 100, DEATH_CROSS_MIN_PNL * 100),
                level="INFO",
                pool=holding.get("pool"),
                symbol=symbol,
                key="cross-skip|" + symbol,
            )
            return False
        ma_fast, ma_slow = _ma_pair(closes)
        return _sell(
            context,
            symbol,
            price,
            "MA5死叉MA20（浮盈 %+.2f%%，MA5 %.3f / MA20 %.3f，滑窗 %d 根，bar %s）"
            % (
                pnl_pct * 100,
                ma_fast if ma_fast is not None else float("nan"),
                ma_slow if ma_slow is not None else float("nan"),
                len(closes),
                holding.get("last_eob") or bar.get("eob") or "-",
            ),
        )
    return False


def _entry_signal(context, bar):
    """判断单根 5 分钟 bar 是否产生买入信号，返回候选 dict 或 None。"""
    symbol = str(bar.get("symbol", "")).upper()
    pool = context.symbol_pool.get(symbol)
    if not pool or symbol in context.holdings:
        return None
    if context.exit_cooldown.get(symbol, 0) > _now(context).timestamp():
        return None
    cfg = context.pool_cfgs.get(pool)
    if not cfg:
        return None

    held_in_pool = len(_pool_held_symbols(context, pool))
    if held_in_pool >= cfg["max_symbols"]:
        _event(
            context,
            "池内持仓已达上限 %d，跳过买入" % cfg["max_symbols"],
            level="INFO",
            pool=pool,
            symbol=symbol,
            key="cap|" + pool,
        )
        return None

    closes = _bar_closes(context, symbol)
    if len(closes) < MID_MA + 1:
        return None
    if not golden_cross(closes, FAST_MA, MID_MA):
        return None
    if not is_ma_rising(closes, FAST_MA):
        return None
    if not _trend_ma_up(context, symbol):
        _event(
            context,
            "5分钟金叉但%sMA%d未向上，暂不买入" % (_trend_label(), TREND_MA),
            level="INFO",
            pool=pool,
            symbol=symbol,
            key="daily-block|" + symbol,
        )
        return None

    price = float(bar.get("close") or 0)
    if price <= 0:
        return None
    return {
        "symbol": symbol,
        "pool": pool,
        "price": price,
        "strength": cross_strength(closes, FAST_MA, MID_MA),
    }


def _try_buy(context, candidate):
    symbol = candidate["symbol"]
    pool = candidate["pool"]
    cfg = context.pool_cfgs.get(pool)
    if not cfg or symbol in context.holdings:
        return False

    held_in_pool = len(_pool_held_symbols(context, pool))
    if held_in_pool >= cfg["max_symbols"]:
        return False

    price = float(candidate["price"])
    lots = int(float(cfg["buy_amount"]) // (price * BUY_LOT))
    if lots < 1:
        _event(
            context,
            "单只买入金额 %.0f 不足一手（现价 %.3f，一手需 %.0f）"
            % (cfg["buy_amount"], price, price * BUY_LOT),
            level="WARN",
            pool=pool,
            symbol=symbol,
            key="lot|" + symbol,
        )
        return False
    volume = lots * BUY_LOT

    try:
        _order_volume(
            symbol=symbol,
            volume=volume,
            side=OrderSide_Buy,
            order_type=OrderType_Market,
            position_effect=PositionEffect_Open,
            price=round(price, 3),
        )
    except Exception as exc:
        _event(
            context,
            "买入委托失败: %s" % exc,
            level="ERROR",
            pool=pool,
            symbol=symbol,
            key="buy-err|" + symbol,
        )
        return False

    tp_price, sl_price = _exit_prices(price, cfg)
    context.holdings[symbol] = {
        "pool": pool,
        "volume": volume,
        "cost": price,
        "last_price": price,
        "tp_price": tp_price,
        "sl_price": sl_price,
        "bought_at": _now(context).timestamp(),
        "max_price": price,
    }
    record = context.bought_today.setdefault(
        symbol, {"date": _today(context), "volume": 0}
    )
    record["date"] = _today(context)
    record["volume"] = int(record.get("volume") or 0) + volume
    context.store.add_trade(
        pool, symbol, "BUY", volume, price, "MA5金叉MA10+日线30MA向上"
    )
    tp_price = context.holdings[symbol]["tp_price"]
    sl_price = context.holdings[symbol]["sl_price"]
    context.last_snapshot = 0.0  # 标记为待刷新，由本轮 on_bar 末尾统一写库
    _event(
        context,
        "买入 %d 股 @%.3f（金额约 %.0f，止盈 %s / 止损 %s）"
        % (
            volume,
            price,
            price * volume,
            "%.3f" % tp_price if tp_price else "未设",
            "%.3f" % sl_price if sl_price else "未设",
        ),
        pool=pool,
        symbol=symbol,
        key="buy|" + symbol,
        every=0,
    )
    return True


# ==================== 生命周期 ====================


def init(context):
    # 状态库：TRADER_STATE_DB 优先；未设置时落在 main.py 所在目录（部署目录）
    context.store = Store(db_path(BASE_DIR))
    context.pool_cfgs = {}
    context.pool_symbols = {}
    context.symbol_pool = {}
    context.holdings = {}
    context.subscribed = set()
    context.daily_cache = {}
    context.event_ts = {}
    context.exit_cooldown = {}
    context.bought_today = {}
    context.trade_date = ""
    context.missing_since = {}
    context.missing_count = {}
    context.seen_position = set()
    context.warmup_done = set()
    context.tdx_sync_done = 0.0
    context.universe_dirty = False
    context.pool_add_done = 0.0
    result_meta = context.store.get_meta(pool_ops.RESULT_KEY) or {}
    try:
        context.pool_request_done = float(result_meta.get("ts") or 0)
    except (TypeError, ValueError, AttributeError):
        context.pool_request_done = 0.0
    context.manual_pool_map = context.store.get_meta("manual_pool_map", {}) or {}
    context.last_param_reload = 0.0
    context.last_snapshot = 0.0
    context.last_equity = 0.0
    # UI 状态上报（最小补丁）用到的内存状态
    context.last_bar_at = None
    context.prev_close_map = {}
    context.close_snapshot = {}
    context.equity_closed_date = ""
    context.names_retry_at = 0.0

    _reset_daily_state(context)
    _load_prev_close_cache(context)
    _restore_equity_close(context)
    if BAR_COUNT < TREND_MA + 1:
        _event(
            context,
            "BAR_COUNT=%d 小于趋势均线所需 %d，趋势条件会一直不满足"
            % (BAR_COUNT, TREND_MA + 1),
            level="WARN",
            key="bar-count",
        )
    _load_params(context, force=True)
    _load_universe(context, force=True)
    _subscribe_symbols(context, sorted(context.symbol_pool.keys()))
    _rebuild_holdings_from_positions(context)
    _snapshot(context, force=True)
    try:
        _prepare_security_names(context)  # 启动时一次性补齐名称，不等次日 09:15
    except Exception as exc:  # 名称只是展示用，失败不能挡住策略启动
        _event(
            context,
            "启动补齐证券名称失败（跳过，稍后自动重试）: %s" % exc,
            level="WARN",
            key="names-init-err",
            every=0,
        )
    _maybe_handle_tdx_request(context)
    _maybe_handle_pool_request(context)
    _maybe_handle_pool_add(context)
    _meta_write(
        context,
        {
            "heartbeat": _ts_text(_now(context)),
            "strategy_status": {
                "strategy_id": STRATEGY_ID,
                "account_masked": _mask(ACCOUNT_ID),
                "mode": MODE,
                "started_at": _ts_text(_now(context)),
                "version": UI_EXPORT_VERSION,
            },
        },
    )

    global _LIVE_CONTEXT
    _LIVE_CONTEXT = context
    try:
        timer(timer_func=ui_refresh, period=UI_REFRESH_MS, start_delay=0)
    except Exception as exc:
        _event(
            context,
            "未启用界面定时刷新（当前模式或 SDK 不支持 timer）: %s" % exc,
            level="WARN",
            key="timer-unsupported",
        )

    schedule(schedule_func=pre_open_prepare, date_rule="1d", time_rule="09:15:00")
    try:
        schedule(
            schedule_func=record_equity_close, date_rule="1d", time_rule="15:05:00"
        )
    except Exception as exc:
        _event(
            context,
            "未启用收盘权益定格（当前模式或 SDK 不支持 schedule）: %s" % exc,
            level="WARN",
            key="equity-sched",
        )
    _event(
        context,
        "策略启动完成：池 %d 个，标的 %d 个，5分钟bar=%s"
        % (len(context.pool_symbols), len(context.symbol_pool), BAR_FREQUENCY),
        key="start",
        every=0,
    )


def pre_open_prepare(context):
    """每个交易日开盘前：重新加载参数与池成分、清掉日线缓存（按新交易日重算 MA30）。"""
    context.daily_cache = {}
    context.bought_today = {}
    context.trade_date = _today(context)
    _load_params(context, force=True)
    _sync_universe_from_tdx(context, reason="盘前")
    _load_universe(context, force=True)
    _refresh_universe_after_subscribe(context)
    _rebuild_holdings_from_positions(context)
    _prepare_prev_close(context)  # 盘前批量取复权昨收，供持仓今日盈亏
    try:
        _prepare_security_names(context)  # 盘前批量刷新证券名称，供页面显示
    except Exception as exc:  # 名称失败不影响后续权益落库
        _event(
            context,
            "盘前刷新证券名称失败（跳过，稍后自动重试）: %s" % exc,
            level="WARN",
            key="names-preopen-err",
            every=0,
        )
    _record_equity(context, force=True)  # 盘前先落一条当日起始权益
    _event(
        context, "盘前准备完成：池 %s" % context.pool_symbols, key="preopen", every=0
    )


def on_bar(context, bars):
    _reset_daily_state(context)
    _load_params(context)

    normalized = []
    for raw in _iter_bars(bars):
        bar = _to_record(raw, BAR_KEYS)
        if not bar:
            _event(
                context,
                "on_bar 收到无法解析的 bar 类型: %s" % type(raw).__name__,
                level="WARN",
                key="bar-bad-type",
            )
            continue
        context.last_bar_at = bar.get("eob")  # 仅内存赋值，由定时器落 meta
        if not isinstance(raw, dict):
            _event(
                context,
                "on_bar 收到非 dict 的 bar（%s），已按字段转为 dict"
                % type(raw).__name__,
                level="INFO",
                key="bar-type-info",
            )
        normalized.append(bar)
    if not normalized:
        return

    # 启动/补订阅后每只票的第一根 bar 只建立跟踪，不判定买卖：
    # 订阅时 SDK 会回补历史 bar，直接判定会用"过去的死叉"在开盘瞬间卖出。
    tradable = []
    for bar in normalized:
        symbol = str(bar.get("symbol", "")).upper()
        if symbol not in context.warmup_done:
            context.warmup_done.add(symbol)
            holding = context.holdings.get(symbol)
            if holding:
                price = float(bar.get("close") or 0)
                if price > 0:
                    holding["last_price"] = price
                    holding["max_price"] = max(
                        float(holding.get("max_price") or 0), price
                    )
                holding["last_eob"] = bar.get("eob") or holding.get("last_eob")
                # 首根 bar 也判止盈/止损（跌破止损不能等），只是不判死叉/回落
                if _try_exit(context, bar, allow_cross=False):
                    continue
            _event(
                context,
                "首根 bar 仅建立跟踪，本轮不判定买卖（防回补数据误触发）",
                pool=(holding or {}).get("pool", ""),
                symbol=symbol,
                key="warmup|" + symbol,
            )
            continue
        tradable.append(bar)

    for bar in tradable:
        _try_exit(context, bar)

    candidates = []
    for bar in tradable:
        signal = _entry_signal(context, bar)
        if signal:
            candidates.append(signal)

    # 同一批里多个标的触发时，按金叉强度排序，先买信号更强的
    candidates.sort(key=lambda item: item["strength"], reverse=True)
    for candidate in candidates:
        _try_buy(context, candidate)

    _snapshot(context)


# ==================== 入口 ====================


def main():
    token = load_token()
    if not token:
        print(
            "未找到可用 token：请在 %s 里只写一行 token（或用环境变量 %s），"
            "不要保留中文注释行" % (TOKEN_FILE, TOKEN_ENV)
        )
        return
    print("使用 token: %s（长度 %d）" % (_mask(token), len(token)))
    if STRATEGY_ID == "REPLACE_WITH_STRATEGY_ID":
        print("请先把 STRATEGY_ID 改成终端里该策略的策略ID")
        return

    global ACCOUNT_ID
    ACCOUNT_ID = load_account_id()
    if MODE == "live":
        if ACCOUNT_ID:
            print("使用账户: %s（下单以 account 参数指定）" % _mask(ACCOUNT_ID))
            print("提示：请确认终端【策略设置】已关联该账户，否则委托会被拒")
        else:
            print("未配置账户 ID：将使用终端【策略设置】里关联的默认账户")
    else:
        print("回测模式：使用回测虚拟账户，不需要 account.local")

    if MODE == "backtest":
        run(
            strategy_id=STRATEGY_ID,
            filename=os.path.basename(__file__),
            mode=MODE_BACKTEST,
            token=token,
            backtest_start_time=BACKTEST_START,
            backtest_end_time=BACKTEST_END,
            backtest_initial_cash=BACKTEST_CASH,
            backtest_commission_ratio=BACKTEST_COMMISSION,
            backtest_slippage_ratio=BACKTEST_SLIPPAGE,
            backtest_adjust=ADJUST_PREV,
        )
    else:
        run(
            strategy_id=STRATEGY_ID,
            filename=os.path.basename(__file__),
            mode=MODE_LIVE,
            token=token,
        )


if __name__ == "__main__":
    main()
