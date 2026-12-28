# -*- coding: utf-8 -*-
"""策略侧名称同步（启动补齐 / 接口兜底 / 增量重试）回归。

监控页显示“代码（未同步）”的根因是名称只在每日 09:15 的 pre_open_prepare
里取一次：策略若在 09:15 之后才启动，就永远等不到这次回调。这里覆盖修复后的
三条路径：启动整批补齐、接口降级、定时器只补缺失且节流。
"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# main.py 需要 gm SDK；测试只关心名称同步，用空模块替身即可。
if "gm" not in sys.modules:
    fake_gm = types.ModuleType("gm")
    fake_gm.__path__ = []
    sys.modules["gm"] = fake_gm
if "gm.api" not in sys.modules:
    sys.modules["gm.api"] = types.ModuleType("gm.api")

import main as strategy  # noqa: E402
import security_names  # noqa: E402
from state_store import Store  # noqa: E402


class FakeContext(object):
    def __init__(self, db_path):
        self.now = datetime(2026, 12, 28, 9, 31, 0)
        self.symbol_pool = {"SHSE.601107": "池A", "SZSE.002576": "池A"}
        self.holdings = {}
        self.store = Store(db_path, seed=False)
        self.event_ts = {}

    def close(self):
        self.store.close()


class SecurityNameSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ctx = FakeContext(os.path.join(self.tmp.name, "state.db"))
        self._saved = {}
        for name in ("get_instruments", "get_instrumentinfos", "get_symbol_infos"):
            self._saved[name] = getattr(strategy, name, None)

    def tearDown(self):
        for name, value in self._saved.items():
            if value is None:
                if hasattr(strategy, name):
                    delattr(strategy, name)
            else:
                setattr(strategy, name, value)
        self.ctx.close()
        self.tmp.cleanup()

    def _patch(self, **funcs):
        for name in ("get_instruments", "get_instrumentinfos", "get_symbol_infos"):
            setattr(strategy, name, funcs.get(name))

    def _names(self):
        payload = self.ctx.store.get_meta(security_names.META_KEY)
        return security_names.names_from_meta(payload)

    def test_startup_fill_writes_all_symbols(self):
        queried = []

        def fake_instruments(symbols=None, **kwargs):
            queried.extend(symbols.split(","))
            return [
                {"symbol": symbol, "sec_name": "名称-" + symbol}
                for symbol in symbols.split(",")
            ]

        self._patch(get_instruments=fake_instruments)
        written = strategy._prepare_security_names(self.ctx)

        self.assertEqual(written, 2)
        self.assertEqual(len(queried), 2)
        self.assertEqual(
            self._names(),
            {"SHSE.601107": "名称-SHSE.601107", "SZSE.002576": "名称-SZSE.002576"},
        )
        self.assertEqual(self.ctx.store.get_meta(security_names.META_KEY)["missing"], 0)

    def test_interface_failure_keeps_cache_and_does_not_raise(self):
        def boom(**kwargs):
            raise RuntimeError("no permission")

        self._patch(
            get_instruments=boom, get_instrumentinfos=boom, get_symbol_infos=boom
        )
        self.ctx.store.set_meta(security_names.META_KEY, {"names": {"SHSE.601107": "旧名"}})

        written = strategy._prepare_security_names(self.ctx)

        self.assertEqual(written, 0)
        self.assertEqual(self._names(), {"SHSE.601107": "旧名"})
        events = self.ctx.store.read_events(10)
        self.assertTrue(any("证券名称同步失败" in row["message"] for row in events))

    def test_old_signature_and_symbol_infos_fallback(self):
        def old_get_instruments(**kwargs):
            raise TypeError("unexpected keyword argument 'skip_suspended'")

        def fake_instrumentinfos(symbols=None, fields=None, df=False):
            return [
                {"symbol": symbol, "sec_name": "兜底-" + symbol}
                for symbol in symbols.split(",")
            ]

        self._patch(
            get_instruments=old_get_instruments,
            get_instrumentinfos=fake_instrumentinfos,
        )
        names = strategy._query_security_names(["SHSE.601107"])
        self.assertEqual(names, {"SHSE.601107": "兜底-SHSE.601107"})

        def boom(**kwargs):
            raise RuntimeError("unavailable")

        def fake_symbol_infos(sec_type1, **kwargs):
            self.assertEqual(sec_type1, 1010)
            return [{"symbol": "SHSE.601107", "sec_name": "公版-601107"}]

        self._patch(
            get_instruments=boom,
            get_instrumentinfos=boom,
            get_symbol_infos=fake_symbol_infos,
        )
        names = strategy._query_security_names(["SHSE.601107"])
        self.assertEqual(names, {"SHSE.601107": "公版-601107"})

    def test_retry_only_queries_missing_and_keeps_existing(self):
        queried = []

        def fake_instruments(symbols=None, **kwargs):
            queried.extend(symbols.split(","))
            return [
                {"symbol": symbol, "sec_name": "新增-" + symbol}
                for symbol in symbols.split(",")
            ]

        self._patch(get_instruments=fake_instruments)
        self.ctx.store.set_meta(
            security_names.META_KEY, {"names": {"SHSE.601107": "已有名称"}}
        )

        written = strategy._prepare_security_names(
            self.ctx, only_missing=True, limit=40
        )

        self.assertEqual(written, 1)
        self.assertEqual(queried, ["SZSE.002576"])
        self.assertEqual(
            self._names(),
            {"SHSE.601107": "已有名称", "SZSE.002576": "新增-SZSE.002576"},
        )

    def test_retry_is_throttled(self):
        calls = []

        def fake_instruments(symbols=None, **kwargs):
            calls.append(symbols)
            return [{"symbol": s, "sec_name": "名称"} for s in symbols.split(",")]

        self._patch(get_instruments=fake_instruments)
        self.ctx.names_retry_at = self.ctx.now.timestamp()

        strategy._maybe_retry_security_names(self.ctx)
        self.assertEqual(calls, [], "节流窗口内不应再查接口")

        self.ctx.names_retry_at = (
            self.ctx.now.timestamp() - strategy.SECURITY_NAME_RETRY_SECONDS - 1
        )
        strategy._maybe_retry_security_names(self.ctx)
        self.assertEqual(calls, ["SHSE.601107,SZSE.002576"])

    def test_startup_fill_reaches_positions_payload(self):
        """写库 → Web 只读展示全链路：补齐后页面不再出现“未同步”。"""
        from readside.db import read_only
        from readside.webdata import build_positions_payload

        self.ctx.store.replace_positions(
            [
                {
                    "symbol": "SHSE.601107",
                    "pool": "池A",
                    "volume": 100,
                    "available": 100,
                    "sellable": 100,
                    "volume_today": 0,
                    "cost": 10.0,
                    "price": 11.0,
                    "fpnl": 100.0,
                    "fpnl_pct": 0.1,
                    "tp_price": 12.0,
                    "sl_price": 9.5,
                    "prev_close": 10.0,
                }
            ]
        )
        self.ctx.symbol_pool = {"SHSE.601107": "池A"}
        self._patch(
            get_instruments=lambda symbols=None, **kwargs: [
                {"symbol": s, "sec_name": "四川成渝"} for s in symbols.split(",")
            ]
        )

        strategy._prepare_security_names(self.ctx)
        with read_only(self.ctx.store.path) as conn:
            payload = build_positions_payload(conn, trade_date="2026-12-28")

        rows = {row["symbol"]: row for row in payload["positions"]}
        self.assertEqual(rows["SHSE.601107"]["name"], "四川成渝")
        self.assertEqual(rows["SHSE.601107"]["name_display"], "四川成渝")


if __name__ == "__main__":
    unittest.main()
