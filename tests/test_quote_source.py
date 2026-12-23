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
        rows = breadth.evaluate_all(cfg, snapshot, allow_transition=True)
        row = [item for item in rows if item["code"] == "000300"][0]
        self.assertEqual(row["status"], "ice")
        self.assertEqual(row["counts"]["down"], 10)
        self.assertAlmostEqual(row["shares"]["down"], 1.0)


class SidecarFetchTest(unittest.TestCase):
    """侧车取数：用假的 PythonApi 验证比例换算、缺失留空、ETF 代理、板块成分。"""

    def setUp(self):
        import importlib.util

        path = ROOT / "scripts" / "quote_sidecar.py"
        spec = importlib.util.spec_from_file_location("quote_sidecar_test", str(path))
        self.sidecar = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.sidecar)
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "quote_bridge.py").write_bytes(
            (ROOT / "scripts" / "quote_bridge.py").read_bytes()
        )
        (self.repo / "readside").mkdir()
        (self.repo / "readside" / "quote_source.py").write_bytes(
            (ROOT / "readside" / "quote_source.py").read_bytes()
        )
        (self.repo / "run").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _install_api(self, values, blocks=None):
        """values: {金字塔代码: field14 原始值}；blocks: {板块名: [代码]}。"""
        sidecar = self.sidecar
        sidecar._API = {
            "get_dynainf": lambda code, field: values.get(code),
            "get_blocks": lambda name, flag: (blocks or {}).get(name),
            "log_debug_info": lambda path, text: None,
        }
        sidecar.PYRAMID_API = True

    def test_pct_scale_and_missing_fields(self):
        self._install_api({"SH600000": -0.0196, "SH600519": 0.44})
        quotes, warnings, detail = self.sidecar.fetch_quotes(
            [("600000", "sh"), ("600519", "sh"), ("600001", "sh")]
        )
        self.assertEqual(len(quotes), 2)
        self.assertEqual(quotes[0]["pct"], -1.96)
        self.assertEqual(quotes[1]["pct"], 44.0)  # 新股首日 +44% 属正常，不能被单位守卫误杀
        self.assertIsNone(quotes[0]["last"])
        self.assertIsNone(quotes[0]["prev_close"])
        self.assertEqual(detail["no_quote"], ["600001"])
        self.assertTrue(any("1 只标的" in item for item in warnings))
        self.assertTrue(any("最新价" in item for item in warnings))

    def test_unit_guard_drops_suspicious_value(self):
        self._install_api({"SH600000": 1.5})  # 1.5 若是百分数→150%，必须丢弃
        quotes, warnings, detail = self.sidecar.fetch_quotes([("600000", "sh")])
        self.assertEqual(quotes, [])
        self.assertEqual(detail["unit_dropped"], ["600000"])
        self.assertTrue(any("单位" in item for item in warnings))

    def test_index_proxy_uses_etf(self):
        self._install_api({"SH000300": 0.0076, "SH510050": 0.015})  # 000016 缺失
        warnings = []
        quotes = self.sidecar.fetch_indices(warnings)
        by_code = {item["code"]: item for item in quotes}
        self.assertEqual(by_code["000300"]["pct"], 0.76)
        self.assertNotIn("proxy", by_code["000300"])
        self.assertEqual(by_code["000016"]["pct"], 1.5)
        self.assertEqual(by_code["000016"]["proxy"], "etf:510050")
        self.assertTrue(any("ETF 510050 代理" in item for item in warnings))
        self.assertTrue(any("000688" in item for item in warnings))  # 科创50 两只 ETF 都没值

    def test_members_from_pyramid_blocks(self):
        self._install_api({}, blocks={"上证50": ["SH600000", "SZ000001", "SH600000"], "沪深300": ["SH600519"]})
        warnings = []
        info = self.sidecar.fetch_members(warnings)
        members = info["members"]
        self.assertEqual(len(members), 3)  # 去重后 2 + 1
        first = [item for item in members if item["index_code"] == "000016"]
        self.assertEqual({item["member_code"] for item in first}, {"600000", "000001"})
        self.assertEqual({item["market"] for item in first}, {"sh", "sz"})
        self.assertEqual(info["details"]["000016"]["block"], "上证50")
        self.assertEqual(info["details"]["000016"]["count"], 2)
        # 缺席的指数必须写明「试过哪些名字、各返回了什么」
        miss = [item for item in warnings if "399006" in item]
        self.assertEqual(len(miss), 1)
        self.assertIn("创业板指", miss[0])
        self.assertIn("返回 None", miss[0])

    def test_member_code_unparsed_is_reported(self):
        self._install_api({}, blocks={"深证100": ["399330.SZ", "SZ159901"]})
        warnings = []
        info = self.sidecar.fetch_members(warnings)
        self.assertEqual(info["unparsed"], ["399330.SZ"])
        self.assertEqual([item["member_code"] for item in info["members"]], ["159901"])
        self.assertTrue(any("无法归一" in item for item in warnings))

    def test_publish_once_end_to_end(self):
        self._install_api(
            {
                "SH000016": 0.012, "SH000300": 0.0076, "SH000688": -0.0265,
                "SH000905": -0.0102, "SZ399006": 0.0042, "SZ399330": 0.0018,
                "SH600000": -0.0196, "SH600519": -0.0132,
            },
            blocks={"上证50": ["SH600000"], "沪深300": ["SH600519"]},
        )
        log = self.sidecar.Logger(str(self.repo / "logs" / "quote_sidecar.log"))
        bridge = self.sidecar._load_bridge(str(self.repo))
        count = self.sidecar.publish_once(str(self.repo), bridge, log, sqlite=True)
        self.assertEqual(count, 8)

        snapshot = json.loads((self.repo / "run" / "quote_snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot["source"], "pyramid:pythonapi")
        self.assertTrue(snapshot["warnings"])
        self.assertEqual(snapshot["stats"]["members"], 2)
        self.assertEqual(snapshot["stats"]["unique_members"], 2)
        self.assertEqual(snapshot["stats"]["member_quotes"], 2)
        self.assertEqual(snapshot["stats"]["no_quote_members"], 0)
        self.assertEqual(snapshot["stats"]["unparsed_members"], 0)
        codes = {item["code"] for item in snapshot["quotes"]}
        self.assertTrue({"1000016", "1000300", "1000688", "1000905", "0399006", "0399330"} <= codes)

        from readside import quote_source

        for name in ("quote_snapshot.json", "quote.sqlite"):
            loaded = quote_source.load(path=self.repo / "run" / name)
            self.assertEqual(loaded["state"], "fresh", loaded["reason"])
            self.assertEqual(loaded["stats"]["indices"], 6)
            self.assertEqual(len(loaded["members"]["000300"]), 1)
            self.assertTrue(loaded["warnings"])

    def test_publish_marks_no_quote_members(self):
        """成分股没行情不能从分母里消失：快照 stats 与页面用的 counts.missing 都要有数。"""
        self._install_api(
            {
                "SH000016": 0.012, "SH000300": 0.0076, "SH000688": -0.0265,
                "SH000905": -0.0102, "SZ399006": 0.0042, "SZ399330": 0.0018,
                "SH600000": -0.0196,
            },
            blocks={"上证50": ["SH600000", "SH600999"]},  # 600999 无行情
        )
        log = self.sidecar.Logger(str(self.repo / "logs" / "q.log"))
        bridge = self.sidecar._load_bridge(str(self.repo))
        self.sidecar.publish_once(str(self.repo), bridge, log, sqlite=True)
        snapshot = json.loads((self.repo / "run" / "quote_snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot["stats"]["members"], 2)
        self.assertEqual(snapshot["stats"]["member_quotes"], 1)
        self.assertEqual(snapshot["stats"]["no_quote_members"], 1)

        from readside import quote_source

        loaded = quote_source.load(path=self.repo / "run" / "quote_snapshot.json")
        self.assertEqual(loaded["stats"]["no_quote_members"], 1)
        self.assertEqual(loaded["stats"]["member_quotes"], 1)

    def test_logger_writes_single_channel(self):
        """同一行只能写一次：不能再调金字塔 log_debug_info 往同一个文件追加（会重复+乱码）。"""
        calls = []
        self._install_api({})
        self.sidecar._API["log_debug_info"] = lambda path, text: calls.append((path, text))
        log = self.sidecar.Logger(str(self.repo / "logs" / "single.log"))
        log.write("repo   = D:\\juejintdx")
        text = (self.repo / "logs" / "single.log").read_text(encoding="utf-8")
        self.assertEqual(len([line for line in text.splitlines() if line.strip()]), 1)
        self.assertEqual(calls, [])

    def test_publish_without_api_raises(self):
        self.sidecar._API = {}
        self.sidecar.PYRAMID_API = False
        bridge = self.sidecar._load_bridge(str(self.repo))
        log = self.sidecar.Logger(str(self.repo / "logs" / "x.log"))
        with self.assertRaises(RuntimeError):
            self.sidecar.publish_once(str(self.repo), bridge, log)


if __name__ == "__main__":
    unittest.main()
