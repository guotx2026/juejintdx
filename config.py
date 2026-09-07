# -*- coding: utf-8 -*-
"""掘金量化 - 通达信板块自动交易系统配置模块。

本文件集中管理资金、板块、入场/出场、止盈止损和扫描策略。
所有金额单位默认为人民币元，比例参数均使用小数或百分比数值，
例如 5% 写为 5.0。
"""

import os

# ---------------------------------------------------------------------------
# 基础路径
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 通达信 .blk 文件所在目录。文件数量可变，交易时段也可能变化。
BLOCK_DIR = BASE_DIR

# 持仓状态持久化文件，用于策略重启后恢复“股票来自哪个板块”及参数快照。
STATE_FILE = os.path.join(BASE_DIR, "state.json")

# 扫描 .blk 文件变化的时间间隔（秒）。实时/仿真模式由 timer() 使用。
SCAN_INTERVAL_SECONDS = 30

# ---------------------------------------------------------------------------
# 运行模式
# ---------------------------------------------------------------------------
# "LIVE"     实盘/仿真，使用 timer() 动态监测 .blk 文件变化。
# "BACKTEST" 回测，不使用 timer()，按交易日/固定周期重新扫描 .blk。
MODE = os.environ.get("BLOCK_TRADE_MODE", "LIVE").upper()

# ---------------------------------------------------------------------------
# 全局资金控制
# ---------------------------------------------------------------------------
# 所有板块合计最大投入资金。超过该金额后，后续板块/股票不再新建仓位。
TOTAL_CAPITAL_LIMIT = 1000000.0

# 为总资金控制保留的现金缓冲，避免行情波动导致账户现金接近极限。
CASH_BUFFER_RATIO = 0.01

# 默认板块参数，未单独配置的板块都会使用这份配置。
DEFAULT_BLOCK_CONFIG = {
    # 该板块最多同时持有的股票只数。
    "max_positions": 10,

    # 每只股票目标买入金额。买入数量 = 目标金额 / 价格（按 100 股取整）。
    "per_stock_value": 50000.0,

    # 该板块合计最大投入资金。所有持仓股票成本之和不得超过该值。
    "block_capital_limit": 200000.0,

    # 是否允许在开盘后新建仓位。
    "allow_new_entry": True,

    # 每日最大买入次数，防止频繁开仓。
    "max_daily_buy_count": 20,

    # ------------------------------------------------------------------
    # 入场条件
    # ------------------------------------------------------------------
    # 支持：
    #   "ma_cross"     短期均线上穿长期均线
    #   "pct_change"   当日涨跌幅达到阈值
    #   "breakout"     突破最近 N 日高点
    "entry_type": "ma_cross",
    "entry_params": {
        "fast_window": 5,
        "slow_window": 20,
        "pct_change": 3.0,
        "breakout_window": 20,
    },

    # ------------------------------------------------------------------
    # 出场条件
    # ------------------------------------------------------------------
    # 支持：
    #   "ma_cross_reverse"  短期均线下穿长期均线
    #   "pct_drop"          当日跌幅达到阈值
    #   "signal_only"       仅依靠止盈止损/回撤止盈
    "exit_type": "ma_cross_reverse",
    "exit_params": {
        "fast_window": 5,
        "slow_window": 20,
        "pct_drop": -3.0,
    },

    # 固定止损，价格相对买入价下跌达到该百分比即卖出。None 表示关闭。
    "stop_loss_pct": 5.0,

    # 固定止盈，价格相对买入价上涨达到该百分比即卖出。None 表示关闭。
    "take_profit_pct": 15.0,

    # 最高点回撤止盈：持仓期间最高价相对买入价涨幅达到 activate_at_pct 后，
    # 从最高价回撤 trailing_drawdown_pct 即卖出。None 表示关闭。
    "trailing_drawdown_pct": 6.0,
    "trailing_activate_at_pct": 8.0,

    # 每只股票单次买入的最大股数上限，0 表示不限制。
    "max_shares_per_stock": 0,

    # 停牌/涨停/跌停/ST 过滤。True 时尽量避免不可交易标的。
    "filter_limit_up_down": True,
    "filter_st": True,
}

# ---------------------------------------------------------------------------
# 单个板块覆盖配置
# ---------------------------------------------------------------------------
# key 为 .blk 文件名去掉扩展名后的名称，统一大写。
# 只需要覆盖与默认值不同的字段，未写出的字段继承 DEFAULT_BLOCK_CONFIG。
BLOCK_CONFIGS = {
    # 示例：可在这里为具体板块单独配置。
    # "CXGN": {
    #     "max_positions": 5,
    #     "per_stock_value": 30000.0,
    #     "block_capital_limit": 120000.0,
    #     "entry_type": "pct_change",
    #     "entry_params": {"pct_change": 2.0},
    #     "stop_loss_pct": 3.0,
    #     "take_profit_pct": 10.0,
    # },
}


# ---------------------------------------------------------------------------
# 其他标的池卖出配置
# ---------------------------------------------------------------------------
# key 为掘金标的池名称（统一大写），这些标的池不属于任何 .blk 板块文件，
# 只做卖出管理，不新建仓位。每个池可以单独设置止盈止损与出场策略。
OTHER_POOL_CONFIGS = {
    # 示例：
    # "MY_POOL": {
    #     "exit_type": "pct_drop",
    #     "exit_params": {"pct_drop": -5.0},
    #     "stop_loss_pct": 8.0,
    #     "take_profit_pct": 20.0,
    #     "trailing_drawdown_pct": 8.0,
    #     "trailing_activate_at_pct": 12.0,
    # },
}

# ---------------------------------------------------------------------------
# 行情与交易参数
# ---------------------------------------------------------------------------
# 订阅周期，可选 "1d"、"60s"、"300s" 等。
FREQUENCY = "60s"

# 订阅历史 bar 数量，用于计算均线/突破指标。
BAR_COUNT = 120

# 委托类型："market" 市价单；"limit" 限价单。
# 实盘上海市场市价单可能涉及保护价，建议默认使用 limit。
ORDER_TYPE = "limit"

# 限价单委托价格相对最新价的比例。例如 1.001 表示买价上浮 0.1%。
ORDER_PRICE_SLIPPAGE = 1.001

# 委托超时等待时间（秒）。
ORDER_TIMEOUT_SECONDS = 10

# 日志级别：DEBUG / INFO / WARNING / ERROR
LOG_LEVEL = "INFO"

# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _merge_override(base, override):
    """浅合并覆盖配置；嵌套 dict 只覆盖显式给出的键。"""
    override = override or {}
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merged = dict(base[key])
            merged.update(value)
            base[key] = merged
        else:
            base[key] = value
    return base


def get_block_config(block_name):
    """返回板块配置，合并默认配置与单个板块覆盖配置。"""
    name = (block_name or "").strip().upper()
    base = dict(DEFAULT_BLOCK_CONFIG)
    return _merge_override(base, BLOCK_CONFIGS.get(name))


def get_other_pool_config(pool_name):
    """返回其他标的池的卖出管理配置，支持按池名单独覆盖。"""
    name = (pool_name or "").strip().upper()
    base = dict(DEFAULT_BLOCK_CONFIG)
    return _merge_override(base, OTHER_POOL_CONFIGS.get(name))
