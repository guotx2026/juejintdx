# -*- coding: utf-8 -*-
"""只读数据侧公共入口。"""

from .calibers import (  # noqa: F401
    account_today_pnl,
    adjusted_nav,
    base_date_for,
    build_equity_series,
    cum_net_flow,
    max_drawdown,
    net_flow,
    position_today_pnl,
    range_return,
    summarize_position_pnl,
)
from .db import DatabaseUnavailable, connect_ro, default_db_path, read_only, schema_status  # noqa: F401
from .service import (  # noqa: F401
    ReadOnlyStore,
    build_account_today_pnl,
    build_equity_view,
    build_positions_view,
    get_cash_flow_check,
)
