# -*- coding: utf-8 -*-
"""自动选股接入：解析、幂等导入、前向收益、统计口径与默认关闭的进池开关。"""

from __future__ import annotations

import json
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import auto_picks
from state_store import Store

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "pick_stats.py"

CALENDAR = [
    "20261201", "20261202", "20261203", "20261204", "20261207",
    "20261208", "20261209", "20261210", "20261211", "20261214",
    "20261215", "20261216",
]

REPORT = """# 盘后选股 2026-12-01

## 板块 5 日涨幅前 5

| 排名 | 板块 | 5日 | 周五 | 成分股 |
|---:|---|---:|---:|---:|
| 1 | 通信设备 | +21.81% | +5.73% | 90 |

## 结果（全市场备选）

| 市场码+代码 | 名称 | 板块 | 首板日 | 回落 | 量比 | 5分钟 |
|---|---|---|---|---:|---|---|
| 0000001 | 一号股 | 软件服务 | 20261126 | -3.6% | 0.78/0.67 | MA5 10.00 / MA10 9.90 / MA20 9.80 |
| 0000002 | 二号股 | 电网设备 | 20261126 | -3.0% | 0.67/0.58 | MA5 20.00 / MA10 19.90 / MA20 19.80 |

## 漏斗

- 最终：2
"""


def write_day(path: Path, rows):
    payload = b"".join(
        struct.pack(
            "<IIIIIfII",
            int(day),
            int(open_ * 100),
            int(high * 100),
            int(low * 100),
            int(close * 100),
            0.0,
            0,
            0,
        )
        for day, open_, high, low, close in rows
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def make_tdx(root: Path):
    write_day(
        root / "vipdoc" / "sh" / "lday" / "sh600000.day",
        [(day, 10, 10, 10, 10) for day in CALENDAR],
    )
    closes = [10.0, 10.5, 10.2, 9.8, 10.4, 11.0, 11.1, 11.3, 11.5, 11.7, 11.9, 12.0]
    highs = [10.2, 10.8, 10.4, 10.0, 10.6, 11.2, 11.3, 11.5, 11.7, 11.9, 12.1, 12.3]
    lows = [9.9, 10.1, 10.0, 9.6, 10.1, 10.8, 10.9, 11.1, 11.3, 11.5, 11.7, 11.9]
    write_day(
        root / "vipdoc" / "sz" / "lday" / "sz000001.day",
        [(day, close, high, low, close) for day, close, high, low in zip(CALENDAR, closes, highs, lows)],
    )
    write_day(
        root / "vipdoc" / "sz" / "lday" / "sz000002.day",
        [(day, 20, 20.1, 19.2, 20) for day in CALENDAR],
    )


def make_picker(root: Path):
    (root / "报告").mkdir(parents=True)
    (root / "历史").mkdir()
    (root / "日志").mkdir()
    (root / "报告" / "20261201.md").write_text(REPORT, encoding="utf-8")
    (root / "历史" / "20261201_涨停回踩.blk").write_bytes(
        "0000001\r\n0000002\r\n".encode("ascii")
    )
    (root / "历史" / "盘中信号_20261201.blk").write_bytes("0000001\r\n".encode("ascii"))
    (root / "日志" / "盘中信号_20261201.log").write_text(
        "14:18:49  0000001 一号股         10.60  +3.00%   "
        "MA5=10.60 MA10=10.50 MA20=10.40  粘合=0.33%  发散=+1.00%  [软件服务]\n",
        encoding="utf-8",
    )


class AutoPickTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "state.db"
        self.store = Store(str(self.db), seed=False)
        self.store.upsert_pool(
            {
                "pool_name": "池C",
                "max_symbols": 2,
                "buy_amount": 10000.0,
                "take_profit": 0.08,
                "stop_loss": 0.04,
                "blk_file": "C.blk",
            }
        )
        self.picker = self.dir / "auto"
        make_picker(self.picker)
        self.tdx = self.dir / "tdx"
        make_tdx(self.tdx)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def import_all(self, **kwargs):
        return auto_picks.import_picker_dir(self.store, self.picker, **kwargs)


class ParseTest(AutoPickTestBase):
    def test_report_mode_and_fields(self):
        picks = auto_picks.parse_report(self.picker / "报告" / "20261201.md")
        self.assertEqual(len(picks), 2)
        first = picks[0]
        self.assertEqual(first["pick_date"], "20261201")
        self.assertEqual(first["code"], "000001")
        self.assertEqual(first["symbol"], "SZSE.000001")
        self.assertEqual(first["batch"], auto_picks.BATCH_CLOSE)
        self.assertIn("全市场备选", first["trigger"])
        self.assertIn("首板日 20261126", first["trigger"])

    def test_intraday_log_has_price_and_board(self):
        picks = auto_picks.parse_intraday_log(self.picker / "日志" / "盘中信号_20261201.log")
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0]["batch"], auto_picks.BATCH_INTRADAY)
        self.assertAlmostEqual(picks[0]["entry_price"], 10.6)
        self.assertEqual(picks[0]["board"], "软件服务")
        self.assertEqual(picks[0]["payload"]["ma5"], 10.6)

    def test_gbk_report_and_names_file(self):
        picker = self.dir / "gbk"
        (picker / "报告").mkdir(parents=True)
        (picker / "报告" / "20261201.md").write_text(REPORT, encoding="gbk")
        picks = auto_picks.parse_report(picker / "报告" / "20261201.md")
        self.assertEqual(picks[0]["name"], "一号股")

        names_dir = self.tdx / "T0002" / "hq_cache"
        names_dir.mkdir(parents=True)
        (names_dir / "infoharbor_ex.code").write_bytes(
            "000001|一号股|0\r\n600000|浦发银行|1\r\n".encode("gbk")
        )
        names = auto_picks.load_names(self.tdx)
        self.assertEqual(names["000001"], "一号股")


class ImportTest(AutoPickTestBase):
    def test_import_dedupes_and_is_idempotent(self):
        first = self.import_all()
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["by_batch"][auto_picks.BATCH_CLOSE], 2)
        self.assertEqual(first["by_batch"][auto_picks.BATCH_INTRADAY], 1)
        # 报告优先于同一天的历史 .blk，日志优先于盘中 .blk
        rows = self.store.conn().execute(
            "SELECT code, batch, source, entry_price FROM stock_picks ORDER BY batch, code"
        ).fetchall()
        close = [dict(row) for row in rows if row["batch"] == "close"]
        self.assertTrue(all(row["source"] == "report" for row in close))
        intraday = [dict(row) for row in rows if row["batch"] == "intraday"]
        self.assertEqual(intraday[0]["source"], "intraday_log")
        self.assertAlmostEqual(intraday[0]["entry_price"], 10.6)

        second = self.import_all()
        self.assertEqual(second["rows_added"], 0)
        self.assertEqual(second["rows_updated"], 3)
        self.assertEqual(
            self.store.conn().execute("SELECT COUNT(*) FROM stock_picks").fetchone()[0], 3
        )

    def test_picker_db_candidates_are_opt_in(self):
        picker_db = self.dir / "picker.db"
        conn = sqlite3.connect(str(picker_db))
        conn.executescript(
            """
            CREATE TABLE track(code TEXT, name TEXT, board TEXT, mkt INT,
              first_date TEXT, lu_date TEXT, entry_price REAL, status TEXT,
              hit_date TEXT, hit_price REAL, days_used INT, ret5 REAL);
            CREATE TABLE signal(date TEXT, code TEXT, name TEXT, board TEXT,
              price REAL, pct REAL, spread REAL, conv REAL, ma5 REAL, ma10 REAL,
              ma20 REAL, lu_date TEXT, ts TEXT);
            """
        )
        conn.execute(
            "INSERT INTO track VALUES('000001','一号股','软件服务',0,'20261201',"
            "'20261126',10.0,'failed',NULL,NULL,5,-1.2)"
        )
        conn.execute(
            "INSERT INTO signal VALUES('20261202','000002','二号股','电网设备',20.0,"
            "2.1,0.4,0.1,20.1,20.0,19.9,'20261126','20261202 10:00:00')"
        )
        conn.commit()
        conn.close()

        plain = self.import_all(picker_db=picker_db)
        self.assertNotIn(auto_picks.BATCH_CANDIDATE, plain["by_batch"])
        self.assertIn(auto_picks.BATCH_INTRADAY, plain["by_batch"])

        full = self.import_all(picker_db=picker_db, include_candidates=True)
        self.assertEqual(full["by_batch"][auto_picks.BATCH_CANDIDATE], 1)
        row = self.store.conn().execute(
            "SELECT * FROM stock_picks WHERE batch='candidate'"
        ).fetchone()
        self.assertEqual(row["code"], "000001")
        self.assertAlmostEqual(row["entry_price"], 10.0)


class ReturnTest(AutoPickTestBase):
    def test_forward_returns_and_drawdown(self):
        self.import_all()
        result = auto_picks.refresh_returns(
            self.store, self.tdx, batch=auto_picks.BATCH_CLOSE
        )
        self.assertEqual(result["status"], "ok")
        rows = {
            row["horizon"]: dict(row)
            for row in self.store.conn().execute(
                "SELECT r.* FROM stock_pick_returns r JOIN stock_picks p ON p.id=r.pick_id "
                "WHERE p.code='000001' AND p.batch='close'"
            )
        }
        self.assertAlmostEqual(rows[1]["return_pct"], 5.0, places=2)
        self.assertAlmostEqual(rows[3]["return_pct"], -2.0, places=2)
        self.assertAlmostEqual(rows[5]["return_pct"], 10.0, places=2)
        self.assertAlmostEqual(rows[10]["return_pct"], 19.0, places=2)
        self.assertAlmostEqual(rows[5]["max_gain_pct"], 12.0, places=2)
        self.assertAlmostEqual(rows[5]["max_drawdown_pct"], -4.0, places=2)
        self.assertAlmostEqual(rows[5]["peak_drawdown_pct"], -11.11, places=2)
        self.assertEqual(rows[5]["target_date"], "20261208")

    def test_missing_calendar_reports_insufficient(self):
        self.import_all()
        result = auto_picks.refresh_returns(self.store, self.dir / "no_tdx")
        self.assertEqual(result["status"], "insufficient_data")
        self.assertIn("找不到交易日历", result["reason"])


class StatsTest(AutoPickTestBase):
    def setUp(self):
        super().setUp()
        self.import_all()
        auto_picks.refresh_returns(self.store, self.tdx, batch=auto_picks.BATCH_CLOSE)

    def test_small_sample_does_not_compute_averages(self):
        result = auto_picks.pick_stats(
            self.db, batch=auto_picks.BATCH_CLOSE, min_samples=5, group_by="batch"
        )
        self.assertEqual(result["status"], "insufficient_data")
        for item in result["horizons"].values():
            self.assertEqual(item["status"], "insufficient_data")
            self.assertNotIn("avg_return_pct", item)
            self.assertEqual(item["n"], 2)

    def test_stats_with_enough_samples(self):
        result = auto_picks.pick_stats(
            self.db,
            batch=auto_picks.BATCH_CLOSE,
            min_samples=2,
            target_pct=2.0,
            group_by="batch",
        )
        self.assertEqual(result["status"], "ok")
        one_day = result["horizons"]["1"]
        self.assertEqual(one_day["n"], 2)
        # 000001 +5%，000002 0%，命中（最高价 >= +2%）只有 000001
        self.assertAlmostEqual(one_day["avg_return_pct"], 2.5, places=2)
        self.assertAlmostEqual(one_day["hit_rate_pct"], 50.0, places=1)
        self.assertIn("close", result["groups"])


class FeedSwitchTest(AutoPickTestBase):
    def test_default_is_disabled_and_never_submits(self):
        config = auto_picks.get_feed_config(self.db)
        self.assertFalse(config["enabled"])
        result = auto_picks.feed_apply(self.store, tdx_root=self.tdx)
        self.assertEqual(result["status"], "disabled")
        self.assertIsNone(self.store.get_meta("pool_request"))

    def test_enable_requires_existing_pool(self):
        with self.assertRaises(auto_picks.AutoPickError):
            auto_picks.set_feed_config(self.store, True, pool="不存在的池")

    def test_enabled_feed_submits_pool_request(self):
        self.import_all()
        auto_picks.set_feed_config(
            self.store, True, pool="池C", max_age_days=30
        )
        result = auto_picks.feed_apply(self.store, tdx_root=self.tdx)
        self.assertEqual(result["status"], "submitted")
        request = self.store.get_meta("pool_request")
        self.assertEqual(request["action"], "add")
        self.assertEqual(request["pool"], "池C")
        self.assertEqual(request["symbols"], ["SZSE.000001", "SZSE.000002"])
        # 投递只写请求，不改 pools 表
        pool = self.store.conn().execute(
            "SELECT max_symbols FROM pools WHERE pool_name='池C'"
        ).fetchone()
        self.assertEqual(pool["max_symbols"], 2)

    def test_stale_pick_is_not_fed(self):
        self.import_all()
        auto_picks.set_feed_config(self.store, True, pool="池C", max_age_days=1)
        result = auto_picks.feed_apply(self.store, tdx_root=self.tdx)
        self.assertEqual(result["status"], "stale")
        self.assertIsNone(self.store.get_meta("pool_request"))

    def test_dry_run_does_not_write_request(self):
        self.import_all()
        auto_picks.set_feed_config(self.store, True, pool="池C", max_age_days=30)
        result = auto_picks.feed_apply(self.store, tdx_root=self.tdx, dry_run=True)
        self.assertEqual(result["status"], "submitted")
        self.assertTrue(result["dry_run"])
        self.assertIsNone(self.store.get_meta("pool_request"))


class CliTest(AutoPickTestBase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(CLI), *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )

    def test_import_and_stats_json(self):
        result = self.run_cli(
            "import", "--dir", str(self.picker), "--tdx", str(self.tdx), "--db", str(self.db)
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["status"], "ok")

        result = self.run_cli(
            "stats", "--db", str(self.db), "--batch", "close",
            "--min-samples", "2", "--refresh", "--tdx", str(self.tdx)
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["horizons"]["1"]["n"], 2)

    def test_feed_status_is_read_only(self):
        result = self.run_cli("feed", "status", "--db", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["default"])
        self.assertFalse(payload["config"]["enabled"])


if __name__ == "__main__":
    unittest.main()
