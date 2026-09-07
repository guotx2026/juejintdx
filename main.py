# -*- coding: utf-8 -*-
"""掘金量化 - 通达信板块自动交易系统主入口。

工作流程：
1. init 时扫描 .blk 文件，每个文件名映射为掘金标的池 universe。
2. 实时/仿真模式使用 timer() 动态监测 .blk 变化；回测使用 schedule()。
3. on_bar 中维护行情历史，执行入场信号和出场/止盈止损。
4. 买入后把“来源板块 + 参数快照”写入 state.json，后续卖出按该板块参数管理。
5. 仅板块文件对应的标的池允许新建仓位；其他标的池按各自卖出配置只监控卖出，
   卖出后逐只从标的池移除，标的池清空后删除。
"""

import os
import traceback

import config
import block_reader
import portfolio
import state_store
import strategies
from datetime import *

# ---------------------------------------------------------------------------
# 兼容导入：本地无掘金 SDK 时仍可做语法/逻辑校验。
# ---------------------------------------------------------------------------
try:
    from gm.api import *  # noqa: F401,F403
    GM_AVAILABLE = True
except Exception:  # noqa: BLE001
    GM_AVAILABLE = False

    # 仅用于无 SDK 环境下的本地单元测试，不影响掘金实际运行。
    OrderSide_Buy = 1
    OrderSide_Sell = 2
    PositionEffect_Open = 1
    PositionEffect_Close = 2
    OrderType_Market = 1
    OrderType_Limit = 2
    MODE_LIVE = 1
    MODE_BACKTEST = 2


def log(context, message):
    """统一日志输出。"""
    text = "[block_trade] {}".format(message)
    try:
        if hasattr(context, "log") and callable(context.log):
            context.log(text)
            return
    except Exception:  # noqa: BLE001
        pass
    print(text)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def get_account(context):
    """获取账户对象。"""
    try:
        return context.account()
    except Exception:  # noqa: BLE001
        return None


def get_cash_dict(context):
    """获取账户现金 dict，兼容旧 account().cash 与新 get_cash()。"""
    try:
        account = get_account(context)
        if account is not None and hasattr(account, "cash"):
            return account.cash
    except Exception:  # noqa: BLE001
        pass

    try:
        if "get_cash" in globals():
            result = get_cash()
            if isinstance(result, dict):
                return result
    except Exception:  # noqa: BLE001
        pass
    return {}


def get_position_dicts(context):
    """返回账户持仓 dict 列表。"""
    try:
        account = get_account(context)
        if account is None:
            return []
        if hasattr(account, "positions") and callable(account.positions):
            positions = account.positions()
            if positions is not None:
                if isinstance(positions, list):
                    return [p for p in positions if p is not None]
                if isinstance(positions, tuple):
                    return [p for p in positions if p is not None]
    except Exception:  # noqa: BLE001
        pass

    try:
        if "get_position" in globals():
            positions = get_position()
            if positions is not None:
                if isinstance(positions, list):
                    return [p for p in positions if p is not None]
                if isinstance(positions, tuple):
                    return [p for p in positions if p is not None]
    except Exception:  # noqa: BLE001
        pass
    return []


def position_volume(position_dict):
    """从账户持仓 dict 中读取持仓数量，兼容掘金不同字段。"""
    for key in ("volume", "amount", "总数量", "持仓数量"):
        value = position_dict.get(key)
        if value is not None:
            try:
                return int(float(value))
            except (TypeError, ValueError):
                pass
    return 0


def normalize_position(position):
    """兼容掘金返回 dict 或 Position 对象。"""
    if isinstance(position, dict):
        return position
    if hasattr(position, "to_dict") and callable(position.to_dict):
        try:
            result = position.to_dict()
            if isinstance(result, dict):
                return result
        except Exception:  # noqa: BLE001
            pass
    if isinstance(getattr(position, "__dict__", None), dict):
        return dict(position.__dict__)
    return {}


def normalize_bar(bar):
    """兼容掘金 bar 返回 dict 或对象。"""
    if isinstance(bar, dict):
        return bar
    if hasattr(bar, "to_dict") and callable(bar.to_dict):
        try:
            result = bar.to_dict()
            if isinstance(result, dict):
                return result
        except Exception:  # noqa: BLE001
            pass
    if isinstance(getattr(bar, "__dict__", None), dict):
        return dict(bar.__dict__)
    # 部分掘金版本 Bar.__dict__ 为 None，改为按常见字段读取。
    result = {}
    for key in ("symbol", "open", "high", "low", "close", "volume",
                "amount", "pre_close", "bob", "eob"):
        value = getattr(bar, key, None)
        if value is not None:
            result[key] = value
    return result


def position_side(position_dict):
    """读取持仓方向；多头通常为 1 或 PositionSide_Long。"""
    side = position_dict.get("side")
    if side is not None:
        try:
            return int(side)
        except (TypeError, ValueError):
            pass
    # 默认视为多头。
    return 1


def position_vwap(position_dict):
    """读取持仓成本价。"""
    for key in ("vwap", "cost_price", "open_price", "price"):
        value = position_dict.get(key)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
    return None


def account_positions_by_symbol(context):
    """将账户持仓整理为 {symbol: position_dict}。"""
    result = {}
    for raw_position in get_position_dicts(context):
        position = normalize_position(raw_position)
        symbol = position.get("symbol")
        if not symbol:
            continue
        volume = position_volume(position)
        if volume <= 0:
            continue
        result[symbol] = position
    return result


def price_round(price):
    """限价委托价格保留两位小数。"""
    try:
        return round(float(price), 2)
    except (TypeError, ValueError):
        return 0.0


def order_type_value():
    """返回掘金委托类型常量。"""
    if config.ORDER_TYPE == "market":
        return OrderType_Market
    return OrderType_Limit


# ---------------------------------------------------------------------------
# 板块扫描与标的池更新
# ---------------------------------------------------------------------------

def current_block_symbols(context):
    """当前所有板块文件中的股票集合。"""
    result = set()
    for block in getattr(context, "blocks", {}).values():
        result.update(block.symbols)
    return result


def get_universe_names():
    """返回掘金当前所有标的池名称；SDK 不可用时返回空列表。"""
    if "universe_get_names" in globals():
        try:
            names = universe_get_names()
            if isinstance(names, (list, tuple)):
                return [str(name) for name in names if name]
        except Exception:  # noqa: BLE001
            pass
    return []


def get_universe_symbols(name):
    """返回指定掘金标的池中的股票；SDK 不可用时返回空列表。"""
    if "universe_get_symbols" in globals():
        try:
            symbols = universe_get_symbols(name)
            if isinstance(symbols, (list, tuple)):
                return [str(symbol) for symbol in symbols if symbol]
        except Exception:  # noqa: BLE001
            pass
    return []


def other_pool_map(context):
    """返回 {symbol: pool_name}，pool_name 为不属于任何板块文件的掘金标的池。"""
    block_names = set(
        (name or "").upper() for name in getattr(context, "blocks", {}).keys()
    )
    configured = set(
        (name or "").upper() for name in config.OTHER_POOL_CONFIGS
    )
    mapping = {}
    for name in get_universe_names():
        pool = (name or "").upper()
        if pool in block_names:
            continue
        for symbol in get_universe_symbols(name):
            current = mapping.get(symbol)
            if current is None or (pool in configured and current not in configured):
                mapping[symbol] = pool
    return mapping


def remove_symbol_from_other_pool(context, pool_name, symbol):
    """卖出成交后，从非板块标的池移除该股票；空池则删除标的池。"""
    pool_name = (pool_name or "").upper()
    symbol = (symbol or "").strip()
    if not pool_name or not symbol:
        return

    block_names = set(
        (name or "").upper() for name in getattr(context, "blocks", {}).keys()
    )
    if pool_name in block_names:
        return

    available = set((name or "").upper() for name in get_universe_names())
    if pool_name not in available:
        return

    remaining = [item for item in get_universe_symbols(pool_name) if item != symbol]
    try:
        if remaining:
            universe_set(pool_name, universe_symbols=remaining)
            log(
                context,
                "已从标的池 {} 移除 {}，剩余 {} 只".format(
                    pool_name, symbol, len(remaining)
                ),
            )
        else:
            universe_delete(pool_name)
            log(context, "标的池 {} 已无股票，已清理".format(pool_name))
    except Exception as exc:  # noqa: BLE001
        log(context, "清理标的池 {} 失败: {}".format(pool_name, exc))


def managed_symbols(context):
    """需要订阅的股票：当前板块股票 + 其他标的池中已持仓股票 + 已持仓股票。"""
    symbols = current_block_symbols(context)
    other_pools = other_pool_map(context)
    for symbol in account_positions_by_symbol(context):
        if symbol in other_pools:
            symbols.add(symbol)
    state = getattr(context, "state", None) or {}
    positions = state.get("positions")
    if isinstance(positions, dict):
        for symbol in positions:
            symbols.add(symbol)
    return symbols


def sync_universe_and_subscribe(context):
    """根据最新板块快照更新掘金标的池，并订阅需要的股票。"""
    new_symbols = managed_symbols(context)
    old_symbols = set(getattr(context, "subscribed_symbols", set()))

    # 更新 universe。新增/变化板块直接重设，已删除板块从掘金删除。
    for name, block in getattr(context, "blocks", {}).items():
        try:
            universe_set(name, block.symbols)
        except Exception as exc:  # noqa: BLE001
            log(context, "更新 universe {} 失败: {}".format(name, exc))

    old_block_names = set(getattr(context, "known_block_names", set()))
    new_block_names = set(getattr(context, "blocks", {}).keys())
    for name in old_block_names - new_block_names:
        try:
            universe_delete(name)
        except Exception as exc:  # noqa: BLE001
            log(context, "删除 universe {} 失败: {}".format(name, exc))
    context.known_block_names = new_block_names

    if new_symbols != old_symbols:
        if old_symbols:
            try:
                unsubscribe(symbols="*", frequency=config.FREQUENCY)
            except Exception as exc:  # noqa: BLE001
                log(context, "取消订阅失败: {}".format(exc))
        if new_symbols:
            try:
                subscribe(
                    symbols=list(new_symbols),
                    frequency=config.FREQUENCY,
                    count=config.BAR_COUNT,
                    wait_group=False,
                )
            except Exception as exc:  # noqa: BLE001
                log(context, "订阅行情失败: {}".format(exc))
        context.subscribed_symbols = new_symbols


def rescan_blocks(context):
    """扫描 .blk 文件，检测新增/删除/变化并同步标的池。"""
    print(f'rescan_blocks进入')
    old_blocks = getattr(context, "blocks", {})
    new_blocks = block_reader.scan_blocks(config.BLOCK_DIR)
    diff = block_reader.diff_blocks(old_blocks, new_blocks)
    print(f'板块:原{old_blocks},新:{new_blocks}')
    context.blocks = new_blocks
    sync_universe_and_subscribe(context)

    if diff["affected"]:
        log(
            context,
            "板块变化: 新增={} 删除={} 变化={}".format(
                diff["added"], diff["removed"], diff["changed"]
            ),
        )
    print(f'rescan_blocks执行完,{datetime.now()}')    
    return diff


def build_symbol_block_map(context):
    """构建 {symbol: block_name} 映射，仅表示“当前板块文件归属”。"""
    print(f'build_symbol_block_map进入')
    mapping = {}
    for name, block in getattr(context, "blocks", {}).items():
        for symbol in block.symbols:
            mapping[symbol] = name
    context.symbol_to_block = mapping
    print(f'build_symbol_block_map执行完,{datetime.now()}')
    #print(f'mapping:{mapping}')
    return mapping


# ---------------------------------------------------------------------------
# 持仓对账
# ---------------------------------------------------------------------------

def ensure_position_state(context, symbol, block_name, account_pos, pool_type="block"):
    """账户已有持仓但本地无记录时，补建来源板块/标的池与参数快照。"""
    print(f'ensure_position_state进入')
    state = context.state
    if state_store.get_position(state, symbol):
        return

    block_name = block_name or getattr(context, "symbol_to_block", {}).get(symbol)
    if not block_name:
        return

    volume = position_volume(account_pos)
    vwap = position_vwap(account_pos)
    if vwap is None or vwap <= 0:
        return

    if pool_type == "other":
        block_config = config.get_other_pool_config(block_name)
    else:
        block_config = config.get_block_config(block_name)
    snapshot = state_store.position_snapshot(block_name, block_config, pool_type=pool_type)
    snapshot.update(
        {
            "symbol": symbol,
            "entry_price": vwap,
            "quantity": volume,
            "cost": vwap * volume,
            "peak_price": vwap,
        }
    )
    state_store.set_position(state, symbol, snapshot)
    log(context, "补建本地持仓记录: {} 来自{} {}".format(
        symbol, "标的池" if pool_type == "other" else "板块", block_name))
    print(f'ensure_position_state执行完,{datetime.now()}')

def adopt_pending_buy(context, symbol, account_pos):
    """委托成交后，根据 pending_buys 或当前板块配置写入本地持仓。"""
    state = context.state
    pending = state.setdefault("pending_buys", {}).pop(symbol, None)
    volume = position_volume(account_pos)
    vwap = position_vwap(account_pos) or 0.0

    block_name = None
    block_config = None
    if pending:
        block_name = pending.get("block_name")
        block_config = pending.get("params")
    if not block_name:
        block_name = getattr(context, "symbol_to_block", {}).get(symbol)
    if not block_config:
        block_config = config.get_block_config(block_name or "") if block_name else config.get_block_config("")

    if not block_name:
        return

    snapshot = {
        "symbol": symbol,
        "block_name": block_name,
        "pool_type": "block",
        "entry_price": vwap,
        "quantity": volume,
        "cost": vwap * volume,
        "peak_price": vwap,
        "params": dict(block_config) if isinstance(block_config, dict) else {},
    }
    state_store.set_position(state, symbol, snapshot)
    log(context, "确认买入持仓: {} 来自板块 {}".format(symbol, block_name))


def reconcile_positions(context):
    """让本地 state 与账户实际持仓尽量一致。"""
    print(f'reconcile_positions进入')
    state = context.state
    if not isinstance(state, dict):
        state = {}
        context.state = state
    positions = state.get("positions")
    if not isinstance(positions, dict):
        positions = {}
        state["positions"] = positions
    pending_buys = state.get("pending_buys")
    if not isinstance(pending_buys, dict):
        pending_buys = {}
        state["pending_buys"] = pending_buys

    account_positions = account_positions_by_symbol(context)
    account_symbols = set(account_positions.keys())

    build_symbol_block_map(context)
    other_pools = other_pool_map(context)

    # 1. 账户有持仓但本地无记录：补建。
    for symbol, account_pos in account_positions.items():
        #print(f'持仓:symbol:{symbol},{account_pos}')
        if not state_store.get_position(state, symbol):
            block_name = getattr(context, "symbol_to_block", {}).get(symbol)
            pool_type = "block" if block_name else "other"
            if not block_name:
                block_name = other_pools.get(symbol)
            if block_name:
                ensure_position_state(
                    context, symbol, block_name, account_pos, pool_type=pool_type
                )

    # 2. pending 买入已成交：确认并持久化来源板块。
    for symbol in list(pending_buys.keys()):
        if symbol in account_positions:
            adopt_pending_buy(context, symbol, account_positions[symbol])

    # 3. 本地有持仓但账户已无持仓：清理（可能有未完成委托，留到下一轮再确认）。
    for symbol in list(state.get("positions", {}).keys()):
        if symbol not in account_symbols and symbol not in state.get("pending_buys", {}):
            position = state_store.get_position(state, symbol)
            block_name = (position or {}).get("block_name")
            state_store.remove_position(state, symbol)
            remove_symbol_from_other_pool(context, block_name, symbol)
            log(context, "账户持仓已清零，移除本地记录: {}".format(symbol))

    # 4. 清理已成交/已撤销标的的重复卖出标记，避免后续重新买入后无法卖出。
    pending_sells = set(getattr(context, "pending_sells", set()))
    context.pending_sells = {s for s in pending_sells if s in account_symbols}

    state_store.reset_daily_counters_if_new_day(state)
    state_store.save_state(state)
    print(f'reconcile_positions退出')

# ---------------------------------------------------------------------------
# 买卖执行
# ---------------------------------------------------------------------------

def make_limit_price(bar, side):
    """生成限价委托价格。买单轻微上浮，卖单轻微下浮。"""
    close = bar.get("close")
    if close is None:
        return 0.0
    close = float(close)
    if side == OrderSide_Buy:
        return price_round(close * config.ORDER_PRICE_SLIPPAGE)
    return price_round(close * (2.0 - config.ORDER_PRICE_SLIPPAGE))


def place_buy(context, symbol, block_name, bar):
    """按板块配置计算仓位并下买单。"""
    state = context.state
    block_config = config.get_block_config(block_name)

    # 板块只数限制。
    max_positions = int(block_config.get("max_positions") or 0)
    if max_positions > 0:
        current_count = portfolio.block_position_count(state, block_name)
        if current_count >= max_positions:
            log(context, "板块 {} 已达最大持仓数 {}，跳过 {}".format(block_name, max_positions, symbol))
            return False

    # 每日买入次数限制。
    max_daily = int(block_config.get("max_daily_buy_count") or 0)
    if max_daily > 0:
        count = state_store.daily_counter(state, "buy_count")
        if count >= max_daily:
            log(context, "已达每日买入上限 {}，跳过 {}".format(max_daily, symbol))
            return False

    price = float(bar.get("close") or 0.0)
    budget = portfolio.budget_for_entry(get_cash_dict(context), state, block_name, block_config, price)
    if budget <= 0:
        log(context, "资金预算不足，跳过 {} 板块 {}".format(symbol, block_name))
        return False

    max_shares = int(block_config.get("max_shares_per_stock") or 0)
    volume = portfolio.quantity_for_budget(budget, price, max_shares=max_shares)
    if volume <= 0:
        log(context, "计算买入数量为 0，跳过 {}".format(symbol))
        return False

    order_price = 0.0
    if order_type_value() == OrderType_Limit:
        order_price = make_limit_price(bar, OrderSide_Buy)

    try:
        order = order_volume(
            symbol=symbol,
            volume=volume,
            side=OrderSide_Buy,
            order_type=order_type_value(),
            position_effect=PositionEffect_Open,
            price=order_price,
        )
    except Exception as exc:  # noqa: BLE001
        log(context, "买入委托失败 {}: {}".format(symbol, exc))
        return False

    # 记录待确认买入，成交后由 reconcile_positions 写入持仓。
    state.setdefault("pending_buys", {})[symbol] = {
        "block_name": block_name,
        "params": state_store.position_snapshot(block_name, block_config)["params"],
        "expected_price": price,
        "expected_volume": volume,
        "order_id": getattr(order, "cl_ord_id", None),
    }
    state_store.increment_daily_counter(state, "buy_count")
    state_store.save_state(state)
    log(context, "买入委托已提交: {} {}股 @ {}".format(symbol, volume, order_price or "市价"))
    return True


def place_sell(context, symbol, bar, reason):
    """按账户实际可卖数量卖出全部持仓。"""
    state = context.state
    position = state_store.get_position(state, symbol)
    if not position:
        return False

    account_positions = account_positions_by_symbol(context)
    account_pos = account_positions.get(symbol)
    volume = position_volume(account_pos) if account_pos else int(position.get("quantity") or 0)
    if volume <= 0:
        return False

    # 避免同一 bar 重复提交卖出委托。
    pending_sells = set(getattr(context, "pending_sells", set()))
    if symbol in pending_sells:
        return False

    order_price = 0.0
    if order_type_value() == OrderType_Limit:
        order_price = make_limit_price(bar, OrderSide_Sell)

    try:
        order = order_volume(
            symbol=symbol,
            volume=volume,
            side=OrderSide_Sell,
            order_type=order_type_value(),
            position_effect=PositionEffect_Close,
            price=order_price,
        )
    except Exception as exc:  # noqa: BLE001
        log(context, "卖出委托失败 {}: {}".format(symbol, exc))
        return False

    context.pending_sells = set(pending_sells)
    context.pending_sells.add(symbol)
    log(context, "卖出委托已提交: {} {}股，原因={}".format(symbol, volume, reason))
    return True


# ---------------------------------------------------------------------------
# 行情处理
# ---------------------------------------------------------------------------

def stored_block_config(position):
    """用持仓保存的参数快照构造卖出管理配置，避免来源池配置变化影响已持仓。"""
    params = position.get("params") or {}
    if position.get("pool_type") == "other":
        cfg = config.get_other_pool_config(position.get("block_name"))
    else:
        cfg = dict(config.DEFAULT_BLOCK_CONFIG)
    cfg.update(params)
    return cfg


def handle_bar(context, bar):
    """处理单根 bar：先管理已有持仓，再判断新入场。"""
    print(f'handle_bar进入')
    symbol = bar.get("symbol")
    if not symbol:
        return

    history = getattr(context, "history", None)
    if history is None:
        history = strategies.BarHistory()
        context.history = history
    history.update(bar)
    records = history.get(symbol)

    state = context.state
    account_positions = account_positions_by_symbol(context)
    position = state_store.get_position(state, symbol)
    has_account_position = symbol in account_positions

    # 持仓管理：使用买入时保存的板块参数。
    if position and has_account_position:
        block_config = stored_block_config(position)
        entry_price = float(position.get("entry_price") or 0.0)
        peak_price = float(position.get("peak_price") or entry_price)

        bar_high = float(bar.get("high") or bar.get("close") or entry_price)
        bar_close = float(bar.get("close") or entry_price)

        # 更新最高价，用于回撤止盈。
        if bar_high > peak_price:
            position["peak_price"] = bar_high
            peak_price = bar_high

        should_exit, risk_reason = portfolio.should_risk_exit(
            block_config, entry_price, bar_close, peak_price
        )
        strategy_exit, strategy_reason = strategies.exit_signal(records, block_config)

        reason = risk_reason or strategy_reason
        if should_exit or strategy_exit:
            if place_sell(context, symbol, bar, reason):
                # 保留 state，等账户持仓清零后再删除；同时写回最高价。
                state_store.save_state(state)
            return

        state_store.save_state(state)
        return

    # 新入场：只买当前板块文件中的股票。
    if position or has_account_position:
        return

    block_name = getattr(context, "symbol_to_block", {}).get(symbol)
    if not block_name:
        return

    block_config = config.get_block_config(block_name)
    if not block_config.get("allow_new_entry", True):
        return

    if strategies.is_filtered_by_name(bar, block_config):
        return

    entered, entry_reason = strategies.entry_signal(records, block_config)
    if not entered:
        return

    place_buy(context, symbol, block_name, bar)
    print(f'handle_bar退出')

# ---------------------------------------------------------------------------
# 掘金回调入口
# ---------------------------------------------------------------------------

def init(context):
    """策略初始化。"""
    context.state = state_store.load_state()
    context.blocks = {}
    context.known_block_names = set()
    context.subscribed_symbols = set()
    context.symbol_to_block = {}
    context.history = strategies.BarHistory()
    context.pending_sells = set()

    rescan_blocks(context)
    reconcile_positions(context)

    if config.MODE == "LIVE":
        # 实时/仿真：timer 周期单位是毫秒。
        interval_ms = int(config.SCAN_INTERVAL_SECONDS * 1000)
        timer(scan_timer, interval_ms, start_delay=1000)
    else:
        # 回测不支持 timer，使用 schedule 在每日开盘后重新扫描。
        try:
            schedule(rescan_blocks, date_rule="1d", time_rule="09:31:00")
        except Exception as exc:  # noqa: BLE001
            log(context, "注册回测扫描计划失败: {}".format(exc))

    log(context, "初始化完成，当前板块数: {}".format(len(context.blocks)))
    print(f'init执行完,{datetime.now()}')

def process_new_entries(context):
    """scan_timer 重扫板块后，用已缓存行情对已加入板块、尚未持仓的股票
    补做一次入场评估，弥补日线 on_bar 每天仅一次的延迟。

    仅处理当前板块中、本地无持仓且账户无持仓、且不在待确认买入中的标的；
    需要 context.history 里已有该股票的历史 bar，否则跳过（等首根 on_bar）。
    """
    state = context.state
    if not isinstance(state, dict):
        return
    pending = state.setdefault("pending_buys", {})
    account_positions = account_positions_by_symbol(context)
    blocks = getattr(context, "blocks", {})
    history = getattr(context, "history", None)
    if history is None:
        print(f'{datetime.now()}没有历史数据跳出')
        return

    for block in blocks.values():
        for symbol in block.symbols:
            # 已有持仓（本地/账户）或已有待确认买入则跳过，交给 on_bar 管理。
            if state_store.get_position(state, symbol):
                continue
            if symbol in account_positions or symbol in pending:
                continue
            block_name = getattr(context, "symbol_to_block", {}).get(symbol)
            if not block_name:
                continue
            block_config = config.get_block_config(block_name)
            if not block_config.get("allow_new_entry", True):
                continue

            records = history.get(symbol)
            if not records:
                continue
            bar = records[-1]
            if strategies.is_filtered_by_name(bar, block_config):
                continue
            entered, entry_reason = strategies.entry_signal(records, block_config)
            if entered:
                log(
                    context,
                    "scan_timer 触发入场: {} 板块{} 原因={}".format(
                        symbol, block_name, entry_reason
                    ),
                )
                place_buy(context, symbol, block_name, bar)


def scan_timer(context):
    """实时/仿真模式下的定时扫描回调。"""
    print(f'scan_timer进入')
    try:
        rescan_blocks(context)
        reconcile_positions(context)
        # 板块变动后立即尝试建仓，弥补日线 on_bar 每天仅一次的延迟。
        process_new_entries(context)
    except Exception as exc:  # noqa: BLE001
        log(context, "定时扫描异常: {}".format(exc))
    print(f'scan_timer执行完,{datetime.now()}')

def on_bar(context, bars):
    """掘金 bar 回调。"""
    print(f'on_bar进入')
    if not bars:
        return
    try:
        # 先完成一次轻量对账，保证 state 与实际持仓同步。
        reconcile_positions(context)

        if not isinstance(bars, (list, tuple)):
            bars = [bars]
        for raw_bar in bars:
            bar = normalize_bar(raw_bar)
            if isinstance(bar, dict):
                handle_bar(context, bar)
    except Exception as exc:  # noqa: BLE001
        log(context, "on_bar 处理异常: {}".format(exc))
        log(context, traceback.format_exc())

    print(f'on_bar执行完,{datetime.now()}')

def on_order_status(context, order):
    """委托状态变化时记录关键信息。"""
    try:
        log(
            context,
            "订单状态: symbol={} status={} volume={} filled_volume={}".format(
                getattr(order, "symbol", ""),
                getattr(order, "status", ""),
                getattr(order, "volume", ""),
                getattr(order, "filled_volume", ""),
            ),
        )
    except Exception:  # noqa: BLE001
        pass


def on_trade(context, trade):
    """成交回报；简单记录即可，持仓由 reconcile_positions 对账。"""
    try:
        log(context, "成交回报: {}".format(trade))
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 掘金运行入口：固定使用标准 run() 格式，参数直接写在下方。
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    '''
    strategy_id策略ID, 由系统生成
    filename文件名, 请与本文件名保持一致
    mode运行模式, 实时模式:MODE_LIVE回测模式:MODE_BACKTEST
    token绑定计算机的ID, 可在系统设置-密钥管理中生成
    backtest_start_time回测开始时间
    backtest_end_time回测结束时间
    backtest_adjust股票复权方式, 不复权:ADJUST_NONE前复权:ADJUST_PREV后复权:ADJUST_POST
    backtest_initial_cash回测初始资金
    backtest_commission_ratio回测佣金比例
    backtest_slippage_ratio回测滑点比例
    backtest_match_mode市价撮合模式，以下一tick/bar开盘价撮合:0，以当前tick/bar收盘价撮合：1
    '''
    run(strategy_id='1dbf78c6-9a45-11f1-9acd-00090faa0001',
        filename='main.py',
        mode=MODE_LIVE,
        # 掘金 token 从环境变量读取，避免明文写入代码/版本库。
        # 运行前请设置：Windows -> set GM_TOKEN=你的token
        #              Linux/Mac -> export GM_TOKEN=你的token
        token=os.environ.get("GM_TOKEN"),
        backtest_start_time='2020-11-01 08:00:00',
        backtest_end_time='2020-11-10 16:00:00',
        backtest_adjust=ADJUST_PREV,
        backtest_initial_cash=10000000,
        backtest_commission_ratio=0.0001,
        backtest_slippage_ratio=0.0001,
        backtest_match_mode=1)
