# -*- coding: utf-8 -*-
"""策略与窗体之间的共享状态层（SQLite，本地单文件，无第三方依赖）。

设计要点：
    * 策略进程写：持仓快照、账户概览、成交、事件、池成分数量
    * 窗体进程写：池参数（可交易个数、单只买入金额、止盈/止损百分比）
    * 两边只通过本文件读写，互不 import 对方，避免与 gm SDK 耦合
    * WAL 模式 + busy_timeout，满足"策略写、窗体读"的并发场景
"""

import json
import os
import sqlite3
import threading
from datetime import datetime

DB_FILENAME = "trader_state.db"

# 首次运行时写入的示例池参数；名称要与终端【交易工具】-【标的池】里的池名一致
DEFAULT_POOLS = [
    {
        "pool_name": "池A",
        "max_symbols": 3,
        "buy_amount": 10000.0,
        "take_profit": 0.08,
        "stop_loss": 0.04,
    },
    {
        "pool_name": "池B",
        "max_symbols": 2,
        "buy_amount": 20000.0,
        "take_profit": 0.10,
        "stop_loss": 0.05,
    },
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS pools (
    pool_name   TEXT PRIMARY KEY,
    max_symbols INTEGER NOT NULL DEFAULT 3,
    buy_amount  REAL    NOT NULL DEFAULT 10000,
    take_profit REAL    NOT NULL DEFAULT 0.08,
    stop_loss   REAL    NOT NULL DEFAULT 0.04,
    trail_trigger  REAL NOT NULL DEFAULT 0,
    trail_drawdown REAL NOT NULL DEFAULT 0,
    blk_file    TEXT,
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS positions (
    symbol     TEXT PRIMARY KEY,
    pool       TEXT,
    volume     INTEGER,
    available  INTEGER,
    sellable   INTEGER,
    volume_today INTEGER,
    cost       REAL,
    price      REAL,
    fpnl       REAL,
    fpnl_pct   REAL,
    tp_price   REAL,
    sl_price   REAL,
    prev_close REAL,
    prev_close_source TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS account (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    nav          REAL,
    available    REAL,
    market_value REAL,
    nav_source   TEXT,
    updated_at   TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT,
    pool   TEXT,
    symbol TEXT,
    side   TEXT,
    volume INTEGER,
    price  REAL,
    amount REAL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT,
    level   TEXT,
    pool    TEXT,
    symbol  TEXT,
    message TEXT
);
CREATE TABLE IF NOT EXISTS equity (
    date         TEXT PRIMARY KEY,
    nav          REAL,
    available    REAL,
    market_value REAL,
    updated_at   TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT
);
"""


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def db_path(base_dir=None):
    """状态库路径：优先环境变量 TRADER_STATE_DB，其次 base_dir，最后当前目录。

    * 设了 TRADER_STATE_DB（写入侧与只读侧共用同一个变量）时一律以它为准，
      部署到 D:\\juejintdx 后策略、控制台、脚本读写同一个库；
    * 没设时用调用方给的目录（main.py / console.py 传自己的所在目录，向后兼容）；
    * 两者都没有时落在当前工作目录，保证从部署目录启动即读写该目录。
    """
    env_path = (os.environ.get("TRADER_STATE_DB") or "").strip()
    if env_path:
        return os.path.abspath(os.path.expanduser(env_path))
    base = base_dir or os.getcwd()
    return os.path.join(base, DB_FILENAME)


class Store(object):
    """一个实例对应一个 DB 文件；每线程持有独立连接。"""

    def __init__(self, path=None, seed=True):
        self.path = path or db_path()
        self._local = threading.local()
        self._init_db(seed=seed)

    # ---------- 连接管理 ----------

    def conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=8000")
            self._local.conn = conn
        return conn

    def _init_db(self, seed=True):
        conn = self.conn()
        conn.executescript(SCHEMA)
        conn.commit()

        # 旧库升级：补 sellable / volume_today 两列（当日可卖、今仓）
        cols = {row[1] for row in conn.execute("PRAGMA table_info(positions)")}
        if "sellable" not in cols:
            conn.execute("ALTER TABLE positions ADD COLUMN sellable INTEGER DEFAULT 0")
        if "volume_today" not in cols:
            conn.execute("ALTER TABLE positions ADD COLUMN volume_today INTEGER DEFAULT 0")
        # 旧库升级：补 prev_close / prev_close_source（复权昨收及其来源）
        if "prev_close" not in cols:
            conn.execute("ALTER TABLE positions ADD COLUMN prev_close REAL")
        if "prev_close_source" not in cols:
            conn.execute("ALTER TABLE positions ADD COLUMN prev_close_source TEXT")

        # 旧库升级：account 补 nav_source（counter / fallback / none）
        account_cols = {row[1] for row in conn.execute("PRAGMA table_info(account)")}
        if "nav_source" not in account_cols:
            conn.execute("ALTER TABLE account ADD COLUMN nav_source TEXT")

        # 旧库升级：pools 补 blk_file（该池对应的通达信板块文件名）
        pool_cols = {row[1] for row in conn.execute("PRAGMA table_info(pools)")}
        if "blk_file" not in pool_cols:
            conn.execute("ALTER TABLE pools ADD COLUMN blk_file TEXT")
        if "trail_trigger" not in pool_cols:
            conn.execute("ALTER TABLE pools ADD COLUMN trail_trigger REAL DEFAULT 0")
        if "trail_drawdown" not in pool_cols:
            conn.execute("ALTER TABLE pools ADD COLUMN trail_drawdown REAL DEFAULT 0")
        conn.commit()
        if seed:
            row = conn.execute("SELECT COUNT(*) AS n FROM pools").fetchone()
            if row["n"] == 0:
                for pool in DEFAULT_POOLS:
                    self.upsert_pool(pool)

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ---------- 池参数 ----------

    def load_pools(self):
        rows = (
            self.conn()
            .execute(
                "SELECT pool_name, max_symbols, buy_amount, take_profit, stop_loss, "
                "trail_trigger, trail_drawdown, blk_file "
                "FROM pools ORDER BY pool_name"
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def upsert_pool(self, pool):
        sql = (
            "INSERT INTO pools(pool_name, max_symbols, buy_amount, take_profit, stop_loss, "
            "trail_trigger, trail_drawdown, blk_file, updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(pool_name) DO UPDATE SET "
            "max_symbols=excluded.max_symbols, buy_amount=excluded.buy_amount, "
            "take_profit=excluded.take_profit, stop_loss=excluded.stop_loss, "
            "trail_trigger=excluded.trail_trigger, trail_drawdown=excluded.trail_drawdown, "
            "blk_file=excluded.blk_file, updated_at=excluded.updated_at"
        )
        conn = self.conn()
        conn.execute(
            sql,
            (
                pool["pool_name"],
                int(pool["max_symbols"]),
                float(pool["buy_amount"]),
                float(pool["take_profit"]),
                float(pool["stop_loss"]),
                float(pool.get("trail_trigger") or 0),
                float(pool.get("trail_drawdown") or 0),
                (pool.get("blk_file") or "").strip() or None,
                now_text(),
            ),
        )
        conn.commit()

    def delete_pool(self, pool_name):
        conn = self.conn()
        conn.execute("DELETE FROM pools WHERE pool_name=?", (pool_name,))
        conn.commit()

    # ---------- 持仓快照 ----------

    def replace_positions(self, rows):
        """整表替换：策略每轮把当前全部持仓写进来，窗体只读。"""
        conn = self.conn()
        ts = now_text()
        with conn:
            conn.execute("DELETE FROM positions")
            conn.executemany(
                "INSERT INTO positions(symbol, pool, volume, available, sellable, volume_today, "
                "cost, price, fpnl, fpnl_pct, tp_price, sl_price, prev_close, "
                "prev_close_source, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        r["symbol"],
                        r.get("pool"),
                        int(r.get("volume") or 0),
                        int(r.get("available") or 0),
                        int(r.get("sellable") or 0),
                        int(r.get("volume_today") or 0),
                        float(r.get("cost") or 0),
                        float(r.get("price") or 0),
                        float(r.get("fpnl") or 0),
                        float(r.get("fpnl_pct") or 0),
                        float(r.get("tp_price") or 0),
                        float(r.get("sl_price") or 0),
                        None
                        if r.get("prev_close") is None
                        else float(r.get("prev_close")),
                        r.get("prev_close_source") or None,
                        ts,
                    )
                    for r in rows
                ],
            )

    def read_positions(self):
        rows = (
            self.conn()
            .execute("SELECT * FROM positions ORDER BY pool, symbol")
            .fetchall()
        )
        return [dict(row) for row in rows]

    # ---------- 账户概览 ----------

    def save_account(self, nav=None, available=None, market_value=None, nav_source=None):
        conn = self.conn()
        conn.execute(
            "INSERT INTO account(id, nav, available, market_value, nav_source, updated_at) "
            "VALUES(1,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET nav=excluded.nav, available=excluded.available, "
            "market_value=excluded.market_value, nav_source=excluded.nav_source, "
            "updated_at=excluded.updated_at",
            (nav, available, market_value, nav_source, now_text()),
        )
        conn.commit()

    def read_account(self):
        row = self.conn().execute("SELECT * FROM account WHERE id=1").fetchone()
        return dict(row) if row else None

    # ---------- 成交与事件 ----------

    def upsert_equity(self, date, nav, available=None, market_value=None):
        """写入/更新某一天的账户总权益：同一天多次调用只保留最新值。"""
        self.conn().execute(
            "INSERT OR REPLACE INTO equity "
            "(date, nav, available, market_value, updated_at) VALUES (?,?,?,?,?)",
            (
                str(date),
                float(nav),
                None if available is None else float(available),
                None if market_value is None else float(market_value),
                now_text(),
            ),
        )
        self.conn().commit()

    def read_equity(self, limit=365):
        """按日期升序读取每日权益（默认最近 365 天）。"""
        rows = (
            self.conn()
            .execute(
                "SELECT date, nav, available, market_value, updated_at "
                "FROM equity ORDER BY date ASC"
            )
            .fetchall()
        )
        data = [dict(row) for row in rows]
        if limit and len(data) > int(limit):
            data = data[-int(limit):]
        return data

    def add_trade(self, pool, symbol, side, volume, price, reason=""):
        conn = self.conn()
        amount = float(volume) * float(price)
        conn.execute(
            "INSERT INTO trades(ts, pool, symbol, side, volume, price, amount, reason) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (now_text(), pool, symbol, side, int(volume), float(price), amount, reason),
        )
        conn.commit()

    def read_trades(self, limit=200):
        rows = (
            self.conn()
            .execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (int(limit),))
            .fetchall()
        )
        return [dict(row) for row in rows]

    def last_buy(self, symbol):
        """最近一条该标的的买入成交，用于反推买入时的标的池。"""
        row = (
            self.conn()
            .execute(
                "SELECT * FROM trades WHERE symbol=? AND side='BUY' "
                "ORDER BY id DESC LIMIT 1",
                (str(symbol).upper(),),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def last_buy_event(self, symbol):
        """最近一条该标的的买入事件，消息里带买入当时的止盈/止损价。"""
        row = (
            self.conn()
            .execute(
                "SELECT * FROM events WHERE symbol=? AND message LIKE '买入 %' "
                "ORDER BY id DESC LIMIT 1",
                (str(symbol).upper(),),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def add_event(self, message, level="INFO", pool="", symbol=""):
        conn = self.conn()
        conn.execute(
            "INSERT INTO events(ts, level, pool, symbol, message) VALUES(?,?,?,?,?)",
            (now_text(), level, pool, symbol, message),
        )
        conn.commit()

    def read_events(self, limit=200):
        rows = (
            self.conn()
            .execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(limit),))
            .fetchall()
        )
        return [dict(row) for row in rows]

    # ---------- 元数据（JSON） ----------

    def set_meta(self, key, value):
        conn = self.conn()
        conn.execute(
            "INSERT INTO meta(key, value, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), now_text()),
        )
        conn.commit()

    def set_meta_many(self, values):
        """一次事务写入多个 meta 键（UI 状态上报合并写，减少提交次数）。"""
        if not values:
            return
        conn = self.conn()
        ts = now_text()
        rows = [
            (str(key), json.dumps(value, ensure_ascii=False), ts)
            for key, value in values.items()
        ]
        with conn:
            conn.executemany(
                "INSERT INTO meta(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                rows,
            )

    def get_meta(self, key, default=None):
        row = (
            self.conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        )
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default
