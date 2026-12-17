# -*- coding: utf-8 -*-
"""只读服务视图与降级规则单测。"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from readside.service import ReadOnlyStore
from tests import fixtures


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = fixtures.make_db(os.path.join(self.tmp.name, "state.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def update(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()


class EquityViewTest(ServiceTestBase):
    def test_equity_view_computes_adjusted_nav_and_verification(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "checked.db"),
            check_through="2026-06-22",
        )
        with ReadOnlyStore(db) as store:
            view = store.equity_view()
        self.assertEqual(view["status"], "ok")
        self.assertEqual(view["base_date"], "2026-06-17")
        self.assertEqual(
            [row["adjusted_nav"] for row in view["rows"]],
            [1000000.0, 1000000.0, 1201000.0],
        )
        self.assertEqual(view["pending_check_dates"], [])
        self.assertAlmostEqual(view["range_return"], 0.201)
        self.assertEqual(view["max_drawdown"]["value"], 0.0)
        self.assertEqual(view["max_drawdown"]["peak_date"], "2026-06-18")

    def test_equity_view_pending_when_today_not_checked(self):
        with ReadOnlyStore(self.db) as store:
            view = store.equity_view()
        self.assertEqual(view["status"], "partial")
        self.assertIn("净入金口径待核对", view["message"])
        self.assertEqual(view["pending_check_dates"], ["2026-06-22"])
        by_date = {row["date"]: row for row in view["rows"]}
        self.assertEqual(by_date["2026-06-18"]["verification"], "verified")
        self.assertEqual(by_date["2026-06-22"]["verification"], "pending")

    def test_equity_view_not_upgraded_without_cash_flows(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "old.db"),
            with_cash_flows=False,
        )
        with ReadOnlyStore(db) as store:
            view = store.equity_view()
        self.assertEqual(view["status"], "not_upgraded")
        self.assertEqual(view["message"], "数据层未升级")
        self.assertEqual(len(view["rows"]), 3)
        self.assertEqual(view["rows"][0]["nav"], 1050000.0)
        self.assertIsNone(view["rows"][0]["adjusted_nav"])
        self.assertIsNone(view["range_return"])

    def test_equity_view_window_keeps_global_base(self):
        with ReadOnlyStore(self.db) as store:
            view = store.equity_view(limit=2)
        self.assertEqual(view["base_date"], "2026-06-17")
        self.assertEqual([row["date"] for row in view["rows"]], ["2026-06-19", "2026-06-22"])
        self.assertEqual([row["cum_net_flow"] for row in view["rows"]], [20000.0, 20000.0])
        self.assertEqual(
            [row["adjusted_nav"] for row in view["rows"]],
            [1000000.0, 1201000.0],
        )

    def test_equity_view_empty_equity_is_not_reported(self):
        self.update("DELETE FROM equity")
        with ReadOnlyStore(self.db) as store:
            view = store.equity_view()
        self.assertEqual(view["status"], "not_reported")
        self.assertIn("尚未记录收盘权益", view["message"])


class PositionsViewTest(ServiceTestBase):
    def test_positions_today_pnl_and_missing_prev_close(self):
        with ReadOnlyStore(self.db) as store:
            view = store.positions_view("2026-06-22")
        self.assertEqual(view["status"], "partial")
        by_symbol = {row["symbol"]: row for row in view["rows"]}
        self.assertEqual(by_symbol["600000"]["today_pnl"], 650.0)
        self.assertEqual(by_symbol["600000"]["pnl_basis"], "actual")
        self.assertFalse(by_symbol["600000"]["missing_prev_close"])
        self.assertEqual(by_symbol["000002"]["today_pnl"], 50.0)
        self.assertFalse(by_symbol["000002"]["missing_prev_close"])
        self.assertIsNone(by_symbol["000001"]["today_pnl"])
        self.assertTrue(by_symbol["000001"]["missing_prev_close"])
        self.assertEqual(by_symbol["000001"]["pnl_basis"], "missing")
        self.assertEqual(view["summary"]["value"], 700.0)
        self.assertEqual(view["summary"]["counted"], 2)
        self.assertEqual(view["summary"]["missing_prev_close_count"], 1)
        self.assertEqual(
            view["summary"]["missing_prev_close_symbols"],
            ["000001"],
        )

    def test_mixed_position_uses_today_buy_average_from_trades(self):
        self.update("UPDATE positions SET today_cost=NULL WHERE symbol='600000'")
        with ReadOnlyStore(self.db) as store:
            view = store.positions_view("2026-06-22")
        row = {item["symbol"]: item for item in view["rows"]}["600000"]
        self.assertEqual(row["pnl_basis"], "actual")
        self.assertAlmostEqual(row["today_pnl"], 640.0, places=6)
        self.assertEqual(row["effective_today_cost"], 10.53)

    def test_mixed_position_falls_back_to_cost_and_marks_estimated(self):
        self.update("UPDATE positions SET today_cost=NULL WHERE symbol='600000'")
        self.update("DELETE FROM trades")
        with ReadOnlyStore(self.db) as store:
            view = store.positions_view("2026-06-22")
        row = {item["symbol"]: item for item in view["rows"]}["600000"]
        self.assertEqual(row["pnl_basis"], "estimated")
        self.assertEqual(row["today_pnl"], 740.0)
        self.assertIn("estimated_today_cost", row["flags"])
        self.assertEqual(view["status"], "partial")

    def test_missing_prev_close_column_returns_not_upgraded(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "no_prev.db"),
            with_prev_close=False,
        )
        with ReadOnlyStore(db) as store:
            view = store.positions_view("2026-06-22")
        self.assertEqual(view["status"], "not_upgraded")
        self.assertIn("prev_close", view["missing_columns"])
        for row in view["rows"]:
            self.assertIsNone(row["today_pnl"])
            self.assertTrue(row["missing_prev_close"])
            self.assertTrue(any(flag.startswith("missing_column:") for flag in row["flags"]))

    def test_empty_positions_is_not_reported(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "empty.db"),
            seed_positions=False,
        )
        with ReadOnlyStore(db) as store:
            view = store.positions_view("2026-06-22")
        self.assertEqual(view["status"], "not_reported")
        self.assertEqual(view["rows"], [])


class AccountPnlViewTest(ServiceTestBase):
    def test_verified_account_pnl(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "checked.db"),
            check_through="2026-06-22",
        )
        with ReadOnlyStore(db) as store:
            result = store.account_today_pnl("2026-06-22")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["verification"], "verified")
        self.assertEqual(result["value"], 201000.0)
        self.assertEqual(result["display"], 201000.0)
        self.assertEqual(result["previous_trade_date"], "2026-06-19")

    def test_pending_check_shows_pending_label(self):
        with ReadOnlyStore(self.db) as store:
            result = store.account_today_pnl("2026-06-22")
        self.assertEqual(result["status"], "not_reported")
        self.assertEqual(result["verification"], "pending")
        self.assertEqual(result["display"], "待核对")
        self.assertEqual(result["value"], 201000.0)

    def test_no_previous_day(self):
        with ReadOnlyStore(self.db) as store:
            result = store.account_today_pnl("2026-06-18")
        self.assertEqual(result["status"], "no_prev_day")
        self.assertEqual(result["display"], "—")
        self.assertIsNone(result["value"])

    def test_missing_account_is_not_reported(self):
        self.update("DELETE FROM account")
        with ReadOnlyStore(self.db) as store:
            result = store.account_today_pnl("2026-06-22")
        self.assertEqual(result["status"], "not_reported")
        self.assertIn("账户概览为空", result["message"])

    def test_missing_cash_flows_is_not_upgraded(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "old.db"),
            with_cash_flows=False,
        )
        with ReadOnlyStore(db) as store:
            result = store.account_today_pnl("2026-06-22")
        self.assertEqual(result["status"], "not_upgraded")
        self.assertEqual(result["message"], "数据层未升级")


class CashFlowCheckTest(ServiceTestBase):
    def test_zero_rows_check_is_verified(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "checked.db"),
            check_through="2026-06-22",
        )
        with ReadOnlyStore(db) as store:
            result = store.cash_flow_check("2026-06-22")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["verification"], "verified")
        self.assertEqual(result["marker"]["rows"], 0)
        self.assertEqual(result["current_rows"], 0)
        self.assertEqual(result["cum_net_flow"], 20000.0)

    def test_missing_key_is_pending(self):
        with ReadOnlyStore(self.db) as store:
            result = store.cash_flow_check("2026-06-22")
        self.assertEqual(result["status"], "not_reported")
        self.assertEqual(result["verification"], "pending")
        self.assertIsNone(result["marker"])

    def test_deleted_flow_invalidates_marker(self):
        self.update(
            "UPDATE cash_flows SET deleted_at='2026-06-22 16:00:00' "
            "WHERE source_ref='auto:wd-0619'"
        )
        with ReadOnlyStore(self.db) as store:
            result = store.cash_flow_check("2026-06-19")
        self.assertEqual(result["verification"], "mismatch")
        self.assertEqual(result["status"], "not_reported")
        self.assertEqual(result["current_rows"], 0)
        self.assertEqual(result["cum_net_flow"], 50000.0)

    def test_missing_cash_flows_is_not_upgraded(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "old.db"),
            with_cash_flows=False,
        )
        with ReadOnlyStore(db) as store:
            result = store.cash_flow_check("2026-06-22")
        self.assertEqual(result["status"], "not_upgraded")


if __name__ == "__main__":
    unittest.main()
