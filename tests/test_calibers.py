# -*- coding: utf-8 -*-
"""口径计算单测：净入金、调整权益、今日盈亏、区间指标。"""

from __future__ import annotations

import unittest
from datetime import date

from readside import calibers


FLOWS = [
    {"trade_date": "2026-06-16", "direction": "DEPOSIT", "amount": 999.0},
    {"trade_date": "2026-06-18", "direction": "DEPOSIT", "amount": 50000.0},
    {"trade_date": "2026-06-19", "direction": "WITHDRAW", "amount": 30000.0},
    {"trade_date": "2026-06-22", "direction": "DEPOSIT", "amount": 1000.0},
]

EQUITY = [
    {"date": "2026-06-18", "nav": 1050000.0},
    {"date": "2026-06-19", "nav": 1020000.0},
    {"date": "2026-06-22", "nav": 1221000.0},
]


class BaseDateTest(unittest.TestCase):
    def test_previous_trading_day_skips_weekend(self):
        self.assertEqual(
            calibers.previous_trading_day(date(2026, 6, 22)),
            date(2026, 6, 19),
        )
        self.assertEqual(
            calibers.previous_trading_day(date(2026, 6, 18)),
            date(2026, 6, 17),
        )

    def test_base_date_is_day_before_first_equity(self):
        self.assertEqual(
            calibers.base_date_for("2026-06-18"),
            date(2026, 6, 17),
        )
        self.assertIsNone(calibers.base_date_for(None))


class NetFlowTest(unittest.TestCase):
    def test_net_flow_by_date(self):
        self.assertEqual(calibers.net_flow(FLOWS, "2026-06-18"), 50000.0)
        self.assertEqual(calibers.net_flow(FLOWS, "2026-06-19"), -30000.0)
        self.assertEqual(calibers.net_flow(FLOWS, "2026-06-22"), 1000.0)
        self.assertEqual(calibers.net_flow(FLOWS, "2026-06-20"), 0.0)

    def test_cum_flow_ignores_before_base(self):
        base = calibers.base_date_for("2026-06-18")
        self.assertEqual(calibers.cum_net_flow(FLOWS, "2026-06-18", base), 50000.0)
        self.assertEqual(calibers.cum_net_flow(FLOWS, "2026-06-19", base), 20000.0)
        self.assertEqual(calibers.cum_net_flow(FLOWS, "2026-06-22", base), 21000.0)
        # 基准日当天及之前的流水不追溯
        self.assertEqual(calibers.cum_net_flow(FLOWS, "2026-06-17", base), 0.0)

    def test_deleted_flow_is_excluded(self):
        flows = [
            {"trade_date": "2026-06-18", "direction": "DEPOSIT", "amount": 100.0},
            {
                "trade_date": "2026-06-18",
                "direction": "DEPOSIT",
                "amount": 900.0,
                "deleted_at": "2026-06-22 10:00:00",
            },
        ]
        self.assertEqual(calibers.net_flow(flows, "2026-06-18"), 100.0)

    def test_invalid_direction_is_not_guessed(self):
        flows = [{"trade_date": "2026-06-18", "direction": "BUY", "amount": 100.0}]
        self.assertEqual(calibers.net_flow(flows, "2026-06-18"), 0.0)

    def test_build_equity_series(self):
        base = calibers.base_date_for("2026-06-18")
        series = calibers.build_equity_series(EQUITY, FLOWS)
        self.assertEqual(series["base_date"], base.isoformat())
        rows = series["rows"]
        self.assertEqual([row["net_flow"] for row in rows], [50000.0, -30000.0, 1000.0])
        self.assertEqual([row["cum_net_flow"] for row in rows], [50000.0, 20000.0, 21000.0])
        self.assertEqual(
            [row["adjusted_nav"] for row in rows],
            [1000000.0, 1000000.0, 1200000.0],
        )

    def test_build_equity_series_with_window_uses_global_base(self):
        # 只取最近两天时，必须传入全局基准日，否则会漏算窗口起点前的流水。
        window = [row for row in EQUITY if row["date"] >= "2026-06-19"]
        series = calibers.build_equity_series(
            window,
            FLOWS,
            base_date="2026-06-17",
        )
        self.assertEqual(series["base_date"], "2026-06-17")
        self.assertEqual(
            [row["cum_net_flow"] for row in series["rows"]],
            [20000.0, 21000.0],
        )
        self.assertEqual(
            [row["adjusted_nav"] for row in series["rows"]],
            [1000000.0, 1200000.0],
        )

    def test_adjusted_nav_returns_none_without_cum(self):
        self.assertIsNone(calibers.adjusted_nav(100.0, None))
        self.assertEqual(calibers.adjusted_nav(100.0, 20.0), 80.0)


class AccountPnlTest(unittest.TestCase):
    def setUp(self):
        self.base = calibers.base_date_for("2026-06-18")
        self.series = calibers.build_equity_series(EQUITY, FLOWS)["rows"]

    def test_verified_account_pnl(self):
        result = calibers.account_today_pnl(
            current_nav=1221000.0,
            current_date="2026-06-22",
            equity_series=self.series,
            flows=FLOWS,
            base_date=self.base,
            check={"rows": 1, "cum_net_flow": 21000.0},
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["verification"], "verified")
        self.assertEqual(result["value"], 200000.0)
        self.assertAlmostEqual(result["pct"], 0.2)
        self.assertEqual(result["display"], 200000.0)
        self.assertEqual(result["previous_trade_date"], "2026-06-19")

    def test_missing_check_marker_returns_pending_not_zero(self):
        result = calibers.account_today_pnl(
            current_nav=1221000.0,
            current_date="2026-06-22",
            equity_series=self.series,
            flows=FLOWS,
            base_date=self.base,
            check=None,
        )
        self.assertEqual(result["status"], "not_reported")
        self.assertEqual(result["verification"], "pending")
        self.assertEqual(result["display"], "待核对")
        # 数值保留供排查，但不能被当成已核对
        self.assertEqual(result["value"], 200000.0)

    def test_no_previous_day(self):
        result = calibers.account_today_pnl(
            current_nav=1050000.0,
            current_date="2026-06-18",
            equity_series=self.series,
            flows=FLOWS,
            base_date=self.base,
            check={"rows": 1, "cum_net_flow": 50000.0},
        )
        self.assertEqual(result["status"], "no_prev_day")
        self.assertIsNone(result["value"])
        self.assertEqual(result["display"], "—")


class PositionPnlTest(unittest.TestCase):
    def base_position(self, **overrides):
        payload = {
            "symbol": "600000",
            "volume": 800,
            "volume_today": 300,
            "cost": 10.2,
            "price": 11.0,
            "prev_close": 10.0,
            "today_cost": 10.5,
        }
        payload.update(overrides)
        return payload

    def test_mixed_position(self):
        result = calibers.position_today_pnl(self.base_position())
        self.assertEqual(result["value"], 650.0)
        self.assertEqual(result["prev_pnl"], 500.0)
        self.assertEqual(result["today_pnl"], 150.0)
        self.assertEqual(result["pnl_basis"], "actual")
        self.assertFalse(result["missing_prev_close"])
        self.assertAlmostEqual(result["pct"], 650.0 / 8150.0)

    def test_ex_rights_prev_close(self):
        result = calibers.position_today_pnl(
            {
                "symbol": "600001",
                "volume": 1000,
                "volume_today": 0,
                "cost": 20.0,
                "price": 19.8,
                "prev_close": 19.5,
            }
        )
        self.assertEqual(result["value"], 300.0)

    def test_mixed_estimated_when_today_cost_missing(self):
        result = calibers.position_today_pnl(
            self.base_position(today_cost=None, cost=10.0)
        )
        self.assertEqual(result["value"], 800.0)
        self.assertEqual(result["pnl_basis"], "estimated")
        self.assertIn("estimated_today_cost", result["flags"])

    def test_missing_prev_close_returns_none(self):
        result = calibers.position_today_pnl(
            self.base_position(prev_close=None, volume_today=0)
        )
        self.assertIsNone(result["value"])
        self.assertIsNone(result["pct"])
        self.assertTrue(result["missing_prev_close"])
        self.assertEqual(result["pnl_basis"], "missing")
        self.assertIn("missing_prev_close", result["flags"])

    def test_pure_today_position_does_not_need_prev_close(self):
        result = calibers.position_today_pnl(
            {
                "symbol": "000002",
                "volume": 100,
                "volume_today": 100,
                "cost": 10.5,
                "price": 11.0,
                "prev_close": None,
            }
        )
        self.assertEqual(result["value"], 50.0)
        self.assertEqual(result["pnl_basis"], "actual")
        self.assertFalse(result["missing_prev_close"])

    def test_summary_excludes_missing_prev_close(self):
        rows = [
            calibers.position_today_pnl(self.base_position()),
            calibers.position_today_pnl(
                self.base_position(symbol="000001", prev_close=None, volume_today=0)
            ),
        ]
        summary = calibers.summarize_position_pnl(rows)
        self.assertEqual(summary["value"], 650.0)
        self.assertEqual(summary["counted"], 1)
        self.assertEqual(summary["missing_prev_close_count"], 1)
        self.assertEqual(summary["missing_prev_close_symbols"], ["000001"])


class RangeMetricsTest(unittest.TestCase):
    def test_range_return(self):
        self.assertAlmostEqual(calibers.range_return([100.0, 110.0, 120.0]), 0.2)
        self.assertIsNone(calibers.range_return([100.0]))
        self.assertIsNone(calibers.range_return([None, None]))

    def test_max_drawdown(self):
        result = calibers.max_drawdown([100.0, 110.0, 105.0, 120.0])
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["value"], 105.0 / 110.0 - 1)
        self.assertEqual(result["peak_index"], 1)
        self.assertEqual(result["trough_index"], 2)

    def test_max_drawdown_needs_two_points(self):
        self.assertIsNone(calibers.max_drawdown([100.0]))
        self.assertIsNone(calibers.max_drawdown([None, 100.0]))


class VerificationTest(unittest.TestCase):
    def test_verified(self):
        self.assertEqual(
            calibers.verification_status({"rows": 1, "cum_net_flow": 20000.0}, 20000.0, 1),
            "verified",
        )

    def test_cum_mismatch(self):
        self.assertEqual(
            calibers.verification_status({"rows": 1, "cum_net_flow": 20000.0}, 21000.0, 1),
            "mismatch",
        )

    def test_rows_mismatch(self):
        self.assertEqual(
            calibers.verification_status({"rows": 1, "cum_net_flow": 20000.0}, 20000.0, 0),
            "mismatch",
        )

    def test_missing_marker_is_pending(self):
        self.assertEqual(calibers.verification_status(None, 20000.0, 1), "pending")


if __name__ == "__main__":
    unittest.main()
