# -*- coding: utf-8 -*-
"""自动选股接入：五级漏斗、ZTHC 旧链路、幂等导入、收益/转化率、默认关闭的进池开关。"""

from __future__ import annotations

import datetime as dt
import json
import os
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

## 结果（全市场备选）

| 市场码+代码 | 名称 | 板块 | 首板日 | 回落 | 量比 | 5分钟 |
|---|---|---|---|---:|---|---|
| 0000001 | 一号股 | 软件服务 | 20261126 | -3.6% | 0.78/0.67 | MA5 10.00 |
| 0000002 | 二号股 | 电网设备 | 20261126 | -3.0% | 0.67/0.58 | MA5 20.00 |
"""


def write_day(path: Path, rows):
    payload = b"".join(
        struct.pack(
            "<IIIIIfII", int(day), int(open_ * 100), int(high * 100),
            int(low * 100), int(close * 100), 0.0, 0, 0,
        )
        for day, open_, high, low, close in rows
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def set_mtime(path: Path, text="20261201"):
    stamp = dt.datetime.strptime(text + "160000", "%Y%m%d%H%M%S").timestamp()
    os.utime(path, (stamp, stamp))


def make_tdx(root: Path):
    write_day(root / "vipdoc" / "sh" / "lday" / "sh600000.day",
              [(day, 10, 10, 10, 10) for day in CALENDAR])
    closes = [10.0, 10.5, 10.2, 9.8, 10.4, 11.0, 11.1, 11.3, 11.5, 11.7, 11.9, 12.0]
    highs = [10.2, 10.8, 10.4, 10.0, 10.6, 11.2, 11.3, 11.5, 11.7, 11.9, 12.1, 12.3]
    lows = [9.9, 10.1, 10.0, 9.6, 10.1, 10.8, 10.9, 11.1, 11.3, 11.5, 11.7, 11.9]
    write_day(
        root / "vipdoc" / "sz" / "lday" / "sz000001.day",
        [(day, close, high, low, close) for day, close, high, low in zip(CALENDAR, closes, highs, lows)],
    )
    for code in ("000002", "000003", "000004"):
        write_day(
            root / "vipdoc" / "sz" / "lday" / ("sz%s.day" % code),
            [(day, 20, 20.1, 19.2, 20) for day in CALENDAR],
        )
    cache = root / "T0002" / "hq_cache"
    cache.mkdir(parents=True)
    (cache / "infoharbor_ex.code").write_bytes(
        "\r\n".join("%s|%s|0" % (code, name) for code, name in (
            ("000001", "一号股"), ("000002", "二号股"), ("000003", "三号股"),
            ("000004", "四号股"), ("830001", "北交股"), ("881007", "通信设备"),
        )).encode("gbk")
    )
    (cache / "tdxzs3.cfg").write_bytes(
        "通信设备|881007|0|0|0|1\r\n元器件|881008|0|0|0|1\r\n".encode("gbk")
    )


def write_blk(path: Path, lines):
    path.write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
    set_mtime(path)


def write_ebk(path: Path, lines):
    path.write_text("1|0|0|\r\n" + "\r\n".join(lines) + "\r\n", encoding="ascii")
    set_mtime(path)


def make_funnel(blocknew: Path, ebk: Path):
    blocknew.mkdir(parents=True)
    write_blk(blocknew / "HXCB.blk", ["0000001", "0000002", "2830001"])
    write_blk(blocknew / "HLCH.blk", ["0000001"])
    write_blk(blocknew / "SLCH.blk", ["0000001", "0000003"])
    write_blk(blocknew / "GZCH.blk", ["0000001", "0000004"])
    write_blk(blocknew / "RMBK.blk", ["1881007", "1881008"])
    ebk.mkdir(parents=True)
    write_ebk(ebk / "1_热门板块.ebk", ["1881007"])
    write_ebk(ebk / "2_候选池.ebk", ["0000001", "0000002"])
    write_ebk(ebk / "3_回落池.ebk", ["0000001"])
    write_ebk(ebk / "4_缩量池.ebk", ["0000001", "0000003"])
    write_ebk(ebk / "5_关注池.ebk", ["0000001", "0000004"])


def make_picker(picker: Path):
    (picker / "报告").mkdir(parents=True)
    (picker / "历史").mkdir()
    (picker / "日志").mkdir()
    (picker / "报告" / "20261201.md").write_text(REPORT, encoding="utf-8")
    (picker / "历史" / "20261201_涨停回踩.blk").write_bytes(b"0000001\r\n0000002\r\n")
    (picker / "历史" / "盘中信号_20261203.blk").write_bytes(b"0000002\r\n")
    (picker / "日志" / "盘中信号_20261203.log").write_text(
        "14:18:49  0000001 一号股         10.60  +3.00%   "
        "MA5=10.60 MA10=10.50 MA20=10.40  粘合=0.33%  发散=+1.00%  [软件服务]\n",
        encoding="utf-8",
    )


def make_workbench(path: Path, signals_table="signal"):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE param(key TEXT PRIMARY KEY, value REAL);
        CREATE TABLE %s(
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, date TEXT, code TEXT,
          name TEXT, board TEXT, price REAL, pct REAL, spread REAL, conv REAL,
          ma5 REAL, ma10 REAL, ma20 REAL, lu_date TEXT, track_id INT);
        """ % signals_table
    )
    conn.executemany("INSERT INTO param VALUES(?,?)", [("win", 5), ("vol_avg", 0.85), ("board_filter", 1)])
    conn.execute(
        "INSERT INTO %s(date,code,name,board,price,pct,spread,conv,ma5,ma10,ma20,lu_date) "
        "VALUES('20261202','000001','一号股','软件服务',10.6,2.1,0.4,0.1,10.6,10.5,10.4,'20261126')"
        % signals_table
    )
    conn.commit()
    conn.close()
    set_mtime(path, "20261202")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "state.db"
        self.store = Store(str(self.db), seed=False)
        self.store.upsert_pool(
            {
                "pool_name": "池C", "max_symbols": 2, "buy_amount": 10000.0,
                "take_profit": 0.08, "stop_loss": 0.04, "blk_file": "C.blk",
            }
        )
        self.tdx = self.dir / "tdx"
        make_tdx(self.tdx)
        self.blocknew = self.dir / "blocknew"
        self.ebk = self.dir / "ebk"
        make_funnel(self.blocknew, self.ebk)
        self.picker = self.dir / "auto"
        make_picker(self.picker)
        self.workbench = self.dir / "data.db"
        make_workbench(self.workbench)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def import_all(self, **kwargs):
        params = dict(
            picker_dir=self.picker,
            blocknew_dir=self.blocknew,
            ebk_dir=self.ebk,
            picker_db=self.workbench,
            tdx_root=self.tdx,
        )
        params.update(kwargs)
        return auto_picks.import_all(self.store, **params)

    def rows(self, sql, params=()):
        return [dict(row) for row in self.store.conn().execute(sql, params).fetchall()]


class FunnelImportTest(Base):
    def test_levels_counts_and_boards(self):
        result = self.import_all()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["funnel_date"], "20261201")
        picks = self.rows(
            "SELECT code, level, level_rank, payload FROM stock_picks WHERE batch='funnel' ORDER BY code"
        )
        levels = {row["code"]: row["level"] for row in picks}
        self.assertEqual(levels["000001"], "focus")
        self.assertEqual(levels["000002"], "candidate")
        self.assertEqual(levels["830001"], "candidate")
        self.assertEqual(levels["000003"], "shrink")
        self.assertEqual(levels["000004"], "focus")
        self.assertNotIn("881007", levels)
        code3 = next(row for row in picks if row["code"] == "000003")
        self.assertEqual(json.loads(code3["payload"])["levels"], ["candidate", "pullback", "shrink"])

        snapshot = self.rows("SELECT * FROM funnel_snapshots")[0]
        self.assertEqual(snapshot["candidate"], 5)
        self.assertEqual(snapshot["pullback"], 3)
        self.assertEqual(snapshot["shrink"], 3)
        self.assertEqual(snapshot["focus"], 2)

        boards = self.rows("SELECT * FROM board_snapshots ORDER BY board_code")
        self.assertEqual([row["board_code"] for row in boards], ["881007", "881008"])
        self.assertEqual(boards[0]["board_name"], "通信设备")

    def test_import_is_idempotent(self):
        first = self.import_all()
        second = self.import_all()
        self.assertGreater(first["rows_added"], 0)
        self.assertEqual(second["rows_added"], 0)
        total = self.store.conn().execute("SELECT COUNT(*) FROM stock_picks").fetchone()[0]
        self.assertEqual(total, len({(r["pick_date"], r["code"], r["batch"]) for r in self.rows("SELECT * FROM stock_picks")}))
        snapshot = self.rows("SELECT * FROM funnel_snapshots")
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(len(self.rows("SELECT * FROM board_snapshots")), 2)
        self.assertEqual(len(self.rows("SELECT * FROM pick_params")), len(auto_picks.WORKBENCH_DEFAULTS) + 0)

    def test_ebk_can_deepen_blocknew_level(self):
        self.import_all()
        write_ebk(self.ebk / "5_关注池.ebk", ["0000001", "0000002", "0000004"])
        self.import_all()
        row = self.rows("SELECT level FROM stock_picks WHERE batch='funnel' AND code='000002'")[0]
        self.assertEqual(row["level"], "focus")
        snapshot = self.rows("SELECT * FROM funnel_snapshots")[0]
        self.assertEqual(snapshot["focus"], 3)

    def test_workbench_params_and_signal(self):
        self.import_all()
        params = {
            row["key"]: row
            for row in self.rows("SELECT * FROM pick_params WHERE snapshot_date='20261202'")
        }
        self.assertEqual(params["win"]["value"], 5.0)
        self.assertEqual(params["win"]["source"], "param")
        self.assertEqual(params["vol_last"]["value"], 0.60)
        self.assertEqual(params["vol_last"]["source"], "default")
        self.assertEqual(params["top_n"]["value"], 5.0)
        self.assertEqual(params["board_filter"]["value"], 1.0)
        signal = self.rows("SELECT * FROM stock_picks WHERE batch='intraday' AND pick_date='20261202'")[0]
        self.assertEqual(signal["level"], "focus")
        self.assertAlmostEqual(signal["entry_price"], 10.6)

    def test_signals_plural_table(self):
        path = self.dir / "plural.db"
        make_workbench(path, signals_table="signals")
        result = auto_picks.read_workbench_db(path)
        self.assertEqual(len(result["records"]), 1)
        self.assertEqual(result["records"][0]["code"], "000001")

    def test_zthc_is_a_separate_batch(self):
        self.import_all()
        batches = {row["batch"] for row in self.rows("SELECT DISTINCT batch FROM stock_picks")}
        self.assertEqual(batches, {"funnel", "zthc", "intraday"})
        zthc = self.rows("SELECT * FROM stock_picks WHERE batch='zthc'")
        self.assertEqual(len({row["code"] for row in zthc}), 2)
        self.assertTrue(all(row["level"] is None for row in zthc))
        intraday_blk = self.rows(
            "SELECT * FROM stock_picks WHERE batch='intraday' AND code='000002' "
            "AND pick_date='20261203'"
        )[0]
        self.assertEqual(intraday_blk["source"], "intraday_blk")
        self.assertEqual(intraday_blk["level"], "focus")


class ReturnAndStatsTest(Base):
    def test_forward_returns_for_funnel(self):
        self.import_all()
        result = auto_picks.refresh_returns(
            self.store, self.tdx, batch="funnel", level="focus"
        )
        self.assertEqual(result["status"], "ok")
        rows = {
            row["horizon"]: row
            for row in self.rows(
                "SELECT r.* FROM stock_pick_returns r JOIN stock_picks p ON p.id=r.pick_id "
                "WHERE p.batch='funnel' AND p.code='000001'"
            )
        }
        self.assertAlmostEqual(rows[1]["return_pct"], 5.0, places=2)
        self.assertAlmostEqual(rows[3]["return_pct"], -2.0, places=2)
        self.assertAlmostEqual(rows[5]["return_pct"], 10.0, places=2)
        self.assertAlmostEqual(rows[10]["return_pct"], 19.0, places=2)
        self.assertAlmostEqual(rows[5]["max_drawdown_pct"], -4.0, places=2)
        self.assertAlmostEqual(rows[5]["peak_drawdown_pct"], -11.11, places=2)

    def test_funnel_conversion_and_insufficient(self):
        self.import_all()
        one_day = auto_picks.funnel_stats(self.db, min_days=5)
        self.assertEqual(one_day["status"], "insufficient_data")
        self.assertEqual(one_day["conversion"], {})
        self.assertEqual(one_day["active_days"], 1)

        conn = self.store.conn()
        conn.execute("DELETE FROM funnel_snapshots")
        samples = [
            ("20261201", 10, 6, 3, 1), ("20261202", 10, 5, 3, 1),
            ("20261203", 12, 6, 2, 1), ("20261204", 8, 4, 2, 0),
            ("20261207", 10, 5, 2, 1),
        ]
        conn.executemany(
            "INSERT INTO funnel_snapshots(snapshot_date,candidate,pullback,shrink,focus) VALUES(?,?,?,?,?)",
            samples,
        )
        conn.commit()
        result = auto_picks.funnel_stats(self.db, min_days=5)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["counts"], {"candidate": 50, "pullback": 26, "shrink": 12, "focus": 4})
        self.assertAlmostEqual(result["conversion"]["candidate_to_pullback_pct"], 52.0)
        self.assertAlmostEqual(result["conversion"]["candidate_to_focus_pct"], 8.0)
        self.assertEqual(result["by_month"]["202612"]["days"], 5)

    def test_pick_stats_reports_both_sections(self):
        self.import_all()
        auto_picks.refresh_returns(self.store, self.tdx, batch="funnel", level="focus")
        result = auto_picks.pick_stats(
            self.db, batch="funnel", level="focus", min_samples=2, min_days=1
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["catalog"]["by_level"]["focus"], 2)
        self.assertEqual(result["horizons"]["1"]["n"], 2)
        self.assertEqual(result["funnel"]["status"], "ok")


class FeedSwitchTest(Base):
    def test_default_is_disabled_and_never_submits(self):
        config = auto_picks.get_feed_config(self.db)
        self.assertFalse(config["enabled"])
        self.assertEqual(config["source"], "focus")
        result = auto_picks.feed_apply(self.store, tdx_root=self.tdx)
        self.assertEqual(result["status"], "disabled")
        self.assertIsNone(self.store.get_meta("pool_request"))

    def test_enable_requires_existing_pool(self):
        with self.assertRaises(auto_picks.AutoPickError):
            auto_picks.set_feed_config(self.store, True, pool="不存在的池")

    def test_focus_and_shrink_sources(self):
        self.import_all()
        auto_picks.set_feed_config(self.store, True, pool="池C", source="focus", max_age_days=30)
        focus = auto_picks.feed_apply(self.store, tdx_root=self.tdx)
        self.assertEqual(focus["status"], "submitted")
        self.assertEqual(focus["symbols"], ["SZSE.000001", "SZSE.000004"])

        auto_picks.set_feed_config(self.store, True, pool="池C", source="shrink", max_age_days=30)
        shrink = auto_picks.feed_apply(self.store, tdx_root=self.tdx)
        self.assertEqual(shrink["status"], "submitted")
        self.assertEqual(shrink["symbols"], ["SZSE.000001", "SZSE.000003", "SZSE.000004"])
        request = self.store.get_meta("pool_request")
        self.assertEqual(request["action"], "add")
        self.assertEqual(self.store.conn().execute(
            "SELECT max_symbols FROM pools WHERE pool_name='池C'"
        ).fetchone()["max_symbols"], 2)

    def test_stale_snapshot_is_not_fed(self):
        self.import_all()
        auto_picks.set_feed_config(self.store, True, pool="池C", source="focus", max_age_days=1)
        result = auto_picks.feed_apply(self.store, tdx_root=self.tdx)
        self.assertEqual(result["status"], "stale")
        self.assertIsNone(self.store.get_meta("pool_request"))

    def test_dry_run_does_not_write_request(self):
        self.import_all()
        auto_picks.set_feed_config(self.store, True, pool="池C", source="focus", max_age_days=30)
        result = auto_picks.feed_apply(self.store, tdx_root=self.tdx, dry_run=True)
        self.assertEqual(result["status"], "submitted")
        self.assertTrue(result["dry_run"])
        self.assertIsNone(self.store.get_meta("pool_request"))


class MigrationTest(unittest.TestCase):
    def test_old_stock_picks_table_gets_level_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(str(path))
            conn.executescript(
                """
                CREATE TABLE stock_picks (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, pick_date TEXT NOT NULL,
                  code TEXT NOT NULL, symbol TEXT, name TEXT, market INTEGER,
                  entry_price REAL, board TEXT, trigger TEXT, batch TEXT NOT NULL,
                  source TEXT NOT NULL, raw_path TEXT, payload TEXT,
                  imported_at TEXT, updated_at TEXT,
                  UNIQUE(pick_date, code, batch));
                INSERT INTO stock_picks(pick_date,code,batch,source)
                  VALUES('20261201','000001','zthc','report');
                """
            )
            conn.commit()
            auto_picks.ensure_schema(conn)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(stock_picks)")}
            self.assertIn("level", cols)
            self.assertIn("level_rank", cols)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM stock_picks").fetchone()[0], 1
            )
            conn.close()


class CliTest(Base):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(CLI), *args], cwd=str(ROOT), capture_output=True, text=True
        )

    def test_import_and_stats_json(self):
        result = self.run_cli(
            "import", "--dir", str(self.picker), "--blocknew-dir", str(self.blocknew),
            "--ebk-dir", str(self.ebk), "--picker-db", str(self.workbench),
            "--tdx", str(self.tdx), "--db", str(self.db),
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["funnel_snapshot"]["focus"], 2)

        result = self.run_cli(
            "stats", "--db", str(self.db), "--batch", "funnel", "--level", "focus",
            "--min-samples", "2", "--min-days", "1", "--refresh", "--tdx", str(self.tdx),
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["funnel"]["status"], "ok")

    def test_feed_status_is_read_only(self):
        result = self.run_cli("feed", "status", "--db", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["default"])
        self.assertEqual(payload["config"]["source"], "focus")


class DiagnoseTest(Base):
    def test_diagnostic_is_read_only_json(self):
        before = (self.workbench.stat().st_mtime_ns, self.db.stat().st_mtime_ns)
        result = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "diagnose_auto_picks.py"),
                "--picker-dir", str(self.picker), "--tdx", str(self.tdx), "--json",
            ],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["conclusions"])
        self.assertTrue(any(item["id"] == "tdx_daily" for item in payload["checks"]))
        after = (self.workbench.stat().st_mtime_ns, self.db.stat().st_mtime_ns)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
