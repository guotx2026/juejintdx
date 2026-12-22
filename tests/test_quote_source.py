# -*- coding: utf-8 -*-
"""实时行情消费层（``readside/quote_source.py``）与发布器（``scripts/quote_bridge.py``）用例。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "scripts" / "quote_bridge.py"

INDEX_CODES = ("000016", "000300", "000688", "000905", "399006", "399330")


def _iso(offset_seconds=0):
    import datetime as dt

    clock = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))) + dt.timedelta(seconds=offset_seconds)
    return clock.strftime("%Y-%m-%d %H:%M:%S")


def _snapshot(quote_ts=None, schema="juejintdx.quote/1", quotes=None, members=None):
    return {
        "schema": schema,
        "source": "pyramid:python",
        "published_at": quote_ts or _iso(),
        "quote_ts": quote_ts or _iso(),
        "session_state": "trading",
        "seq": 7,
        "quotes": quotes
        if quotes is not None
        else [
            {"code": "000300", "market": "sh", "name": "沪深300", "last": 3980.0, "prev_close": 3950.0, "pct": 0.76},
            {"code": "600000", "market": "sh", "name": "浦发银行", "last": 10.0, "prev_close": 10.2, "pct": -1.96},
            {"code": "600519", "market": "sh", "name": "贵州茅台", "last": 1500.0, "prev_close": 1520.0, "pct": -1.32},
        ],
        "members": members if members is not None else [{"index_code": "000300", "member_code": "600000"},
                                                         {"index_code": "000300", "member_code": "600519"}],
    }


class QuoteSourceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.path = self.base / "quote_snapshot.json"
        self._old = os.environ.get("BREADTH_QUOTE")
        os.environ["BREADTH_QUOTE"] = str(self.path)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("BREADTH_QUOTE", None)
        else:
            os.environ["BREADTH_QUOTE"] = self._old
        self._tmp.cleanup()

    def write(self, payload):
        self.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_missing_snapshot(self):
        from readside import quote_source

        loaded = quote_source.load()
        self.assertEqual(loaded["state"], "missing")
        self.assertEqual(loaded["stats"]["quotes"], 0)

    def test_fresh_json(self):
        from readside import quote_source

        self.write(_snapshot())
        loaded = quote_source.load()
        self.assertEqual(loaded["state"], "fresh")
        self.assertEqual(loaded["stats"]["quotes"], 3)
        self.assertEqual(loaded["stats"]["members"], 2)
        self.assertEqual(loaded["stats"]["indices"], 1)
        self.assertEqual(loaded["index_pcts"]["000300"]["pct"], 0.76)
        self.assertIn("1600000", loaded["members"]["000300"])

    def test_stale_by_quote_ts(self):
        from readside import quote_source

        self.write(_snapshot(quote_ts=_iso(-600)))
        loaded = quote_source.load(max_age=90)
        self.assertEqual(loaded["state"], "stale")
        self.assertGreater(loaded["age_seconds"], 90)
        self.assertIn("超过阈值", loaded["reason"])

    def test_invalid_schema_and_broken_json(self):
        from readside import quote_source

        self.write(_snapshot(schema="other/9"))
        self.assertEqual(quote_source.load()["state"], "invalid")
        self.path.write_text("{broken", encoding="utf-8")
        loaded = quote_source.load()
        self.assertEqual(loaded["state"], "invalid")
        self.assertIn("JSON", loaded["reason"])

    def test_disabled_by_env(self):
        from readside import quote_source

        self.write(_snapshot())
        os.environ["BREADTH_QUOTE"] = "off"
        self.assertEqual(quote_source.load()["state"], "disabled")

    def test_publisher_selftest_writes_both_channels(self):
        out = self.base / "run"
        result = subprocess.run(
            [sys.executable, str(BRIDGE), "selftest", "--out", str(out)],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "ok")
        for channel in ("json", "sqlite"):
            self.assertEqual(payload["reads"][channel]["state"], "fresh")
            self.assertEqual(payload["reads"][channel]["quotes"], 9)

        from readside import quote_source

        for name in ("quote_snapshot.json", "quote.sqlite"):
            loaded = quote_source.load(path=out / name)
            self.assertEqual(loaded["state"], "fresh", "%s: %s" % (name, loaded["reason"]))
            self.assertEqual(loaded["stats"]["indices"], 6)

    def test_bridge_drops_bad_rows(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import quote_bridge  # noqa: PLC0415 - 测试内按路径导入
        finally:
            sys.path.pop(0)
        snapshot, report = quote_bridge.normalize(
            {"quotes": [
                {"code": "600000", "market": "sh", "last": 10, "prev_close": 10},
                {"code": "abc"},
                {"code": "000001", "last": 11, "pct": 999},
            ]}
        )
        self.assertEqual(report["quotes"], 1)
        self.assertEqual(report["dropped"], 2)
        self.assertEqual(snapshot["quotes"][0]["code"], "1600000")


class BreadthRealtimeTest(unittest.TestCase):
    """breadth.collect / build_payload 的实时优先与降级行为。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.path = self.base / "quote_snapshot.json"
        self.config_dir = self.base / "config"
        self._old = {key: os.environ.get(key) for key in ("BREADTH_QUOTE", "BREADTH_CONFIG_DIR")}
        os.environ["BREADTH_QUOTE"] = str(self.path)
        os.environ["BREADTH_CONFIG_DIR"] = str(self.config_dir)

    def tearDown(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _write(self, payload):
        self.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_realtime_overlay_counts_and_payload(self):
        from readside import breadth

        self._write(_snapshot())
        snapshot = breadth.collect(tdx_root=str(self.base / "no-tdx"))
        self.assertEqual(snapshot["quote_mode"], "realtime")
        self.assertEqual(snapshot["quote_source"], "realtime")
        row = [item for item in snapshot["indices"] if item["code"] == "000300"][0]
        self.assertEqual(row["index_pct"], 0.76)
        self.assertEqual(row["index_source"], "realtime")
        self.assertEqual(row["quote_source"], "realtime")
        self.assertEqual(row["counts"]["up"], 0)
        self.assertEqual(row["counts"]["down"], 2)
        self.assertEqual(row["counts"]["traded"], 2)
        self.assertEqual(row["constituents"]["source"], "realtime")

        rows = breadth.evaluate_all(breadth.load_config()["config"], snapshot)
        breadth.store_snapshot(snapshot, rows)
        payload = breadth.build_payload()
        self.assertEqual(payload["quote_source"], "realtime")
        self.assertEqual(payload["quote_mode"], "realtime")
        self.assertEqual(payload["realtime"]["state"], "fresh")
        self.assertEqual(payload["freshness"]["level"], "ok")
        self.assertIn("实时行情", payload["freshness"]["label"])

    def test_member_without_quote_counts_missing(self):
        from readside import breadth

        self._write(
            _snapshot(
                quotes=[{"code": "000300", "market": "sh", "last": 3980.0, "prev_close": 3950.0, "pct": 0.76}],
                members=[{"index_code": "000300", "member_code": "600000"}],
            )
        )
        row = [item for item in breadth.collect(tdx_root=str(self.base / "no-tdx"))["indices"]
               if item["code"] == "000300"][0]
        self.assertEqual(row["counts"]["missing"], 1)
        self.assertEqual(row["counts"]["traded"], 0)

    def test_stale_snapshot_falls_back_with_explicit_label(self):
        from readside import breadth

        self._write(_snapshot(quote_ts=_iso(-3600)))
        snapshot = breadth.collect(tdx_root=str(self.base / "no-tdx"))
        self.assertNotEqual(snapshot["quote_mode"], "realtime")
        self.assertTrue(any("实时快照已过期" in item for item in snapshot["warnings"]))
        fresh = breadth.freshness(snapshot)
        self.assertIn("实时源停更", fresh["label"])
        self.assertIn("已回退日线", fresh["label"])
        self.assertIn(fresh["level"], ("warn", "bad"))

    def test_invalid_snapshot_keeps_daily_path(self):
        from readside import breadth

        self.path.write_text("{nope", encoding="utf-8")
        snapshot = breadth.collect(tdx_root=str(self.base / "no-tdx"))
        self.assertEqual(snapshot["realtime"]["state"], "invalid")
        self.assertTrue(any("实时快照不可用" in item for item in snapshot["warnings"]))
        self.assertNotEqual(snapshot["quote_mode"], "realtime")

    def test_realtime_interval_shrinks_loop(self):
        from readside import breadth

        self._write(_snapshot())
        self.assertEqual(breadth.effective_interval(), breadth.realtime_interval_seconds())
        os.environ["BREADTH_QUOTE"] = str(self.base / "absent.json")
        self.assertEqual(breadth.effective_interval(), breadth.scan_interval_seconds())

    def test_realtime_counts_drive_status(self):
        from readside import breadth

        quotes = [{"code": "000300", "market": "sh", "last": 3900.0, "prev_close": 3975.0, "pct": -1.89}]
        members = []
        for index in range(10):
            code = "60001%d" % index
            quotes.append({"code": code, "market": "sh", "last": 9.0, "prev_close": 10.0, "pct": -10.0})
            members.append({"index_code": "000300", "member_code": code})
        self._write(_snapshot(quotes=quotes, members=members))

        snapshot = breadth.collect(tdx_root=str(self.base / "no-tdx"))
        cfg = breadth.load_config()["config"]
        rows = breadth.evaluate_all(cfg, snapshot)
        row = [item for item in rows if item["code"] == "000300"][0]
        self.assertEqual(row["status"], "ice")
        self.assertEqual(row["counts"]["down"], 10)
        self.assertAlmostEqual(row["shares"]["down"], 1.0)


if __name__ == "__main__":
    unittest.main()
