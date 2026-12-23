# -*- coding: utf-8 -*-
"""市场温度（冰点/沸点）：口径、阈值边界、切换留痕、配置降级、只读边界。"""

from __future__ import annotations

import importlib.util
import os
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from readside import breadth

TZ = timezone(timedelta(hours=8))
CALENDAR = [20261215, 20261216, 20261217, 20261218, 20261221, 20261222]
LAST_DAY = 20261222


def write_day(path: Path, rows) -> None:
    """rows: [(YYYYMMDD, open, high, low, close), ...]，收盘价按 *100 取整存盘。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"".join(
            struct.pack(
                "<IIIIIfII",
                int(day), int(open_ * 100), int(high * 100), int(low * 100), int(close * 100), 0.0, 0, 0,
            )
            for day, open_, high, low, close in rows
        )
    )


def block_blob(name: str, codes, header: int = 13) -> bytes:
    """构造通达信 block_zs.dat 的一条板块记录。"""
    raw = name.encode("gbk")
    raw = raw + b"\x00" * max(0, 9 - len(raw))
    head = raw + (b"\x00" * (header - 11)) + struct.pack("<H", len(codes))
    return head + b"".join(code.encode("ascii") for code in codes)


def code_of(index: int, market: str = "sh") -> str:
    prefix = "60" if market == "sh" else "00"
    return ("1" if market == "sh" else "0") + (prefix + "%04d" % index)


class BreadthCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.tdx = self.root / "tdx"
        self.cfg = self.root / "config"
        (self.tdx / "vipdoc" / "sh" / "lday").mkdir(parents=True)
        (self.tdx / "vipdoc" / "sz" / "lday").mkdir(parents=True)
        (self.tdx / "T0002" / "hq_cache").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    # ---- 构造数据 ----

    def index_file(self, code: str, market: str, prev: float, last: float, days=(20261219, LAST_DAY)) -> None:
        write_day(
            self.tdx / "vipdoc" / market / "lday" / ("%s%s.day" % (market, code)),
            [(days[0], prev, prev, prev, prev), (days[1], prev, prev, prev, last)],
        )

    def stock(self, code7: str, prev: float, last: float, days=(20261219, LAST_DAY)) -> None:
        market = "sh" if code7[0] == "1" else "sz"
        write_day(
            self.tdx / "vipdoc" / market / "lday" / ("%s%s.day" % (market, code7[1:])),
            [(days[0], prev, prev, prev, prev), (days[1], prev, prev, prev, last)],
        )

    def blocks(self, mapping, header: int = 13) -> None:
        blob = b""
        for name, codes in mapping.items():
            blob += block_blob(name, codes, header=header)
        (self.tdx / "T0002" / "hq_cache" / "block_zs.dat").write_bytes(blob)

    def names(self, mapping) -> None:
        text = "\r\n".join("%s|%s|0" % (code, name) for code, name in mapping.items())
        (self.tdx / "T0002" / "hq_cache" / "infoharbor_ex.code").write_bytes(text.encode("gbk"))

    def hs300(self, up: int, flat: int, down: int) -> list:
        """造一只沪深300成分：上涨 / 平盘 / 下跌，返回 7 位代码。"""
        codes = []
        index = 0
        for kind, count in (("up", up), ("flat", flat), ("down", down)):
            for _ in range(count):
                index += 1
                code7 = code_of(index)
                last = {"up": 10.5, "flat": 10.0, "down": 9.5}[kind]
                self.stock(code7, 10.0, last)
                codes.append(code7)
        return codes

    def scan(self, now: datetime = None, tdx=None) -> dict:
        return breadth.collect_and_store(
            tdx_root=tdx or self.tdx,
            directory=self.cfg,
            now=now or datetime(2026, 12, 22, 15, 30, tzinfo=TZ),
            min_gap=0,
        )

    def payload(self, now: datetime = None) -> dict:
        return breadth.build_payload(
            directory=self.cfg,
            now=now or datetime(2026, 12, 22, 15, 30, tzinfo=TZ),
        )

    def row(self, payload: dict, code: str) -> dict:
        for item in payload["indices"]:
            if item["code"] == code:
                return item
        raise AssertionError("payload 里没有 %s" % code)


class DayFileTest(BreadthCase):
    def test_tail_reads_last_two_bars(self):
        self.index_file("000300", "sh", 4000.0, 3920.0)
        rows = breadth.read_day_tail(breadth.day_path(str(self.tdx), "sh", "000300"), 2)
        self.assertEqual([row[0] for row in rows], [20261219, LAST_DAY])
        self.assertAlmostEqual(breadth._pct(rows), -2.0, places=2)

    def test_missing_and_short_files_degrade(self):
        self.assertEqual(breadth.read_day_tail(str(self.root / "nope.day"), 2), [])
        path = self.tdx / "vipdoc" / "sh" / "lday" / "sh600001.day"
        write_day(path, [(LAST_DAY, 10, 10, 10, 10)])
        self.assertIsNone(breadth._pct(breadth.read_day_tail(path, 2)))

    def test_block_dat_parses_both_header_layouts(self):
        for header in (13, 11):
            blob = block_blob("沪深300", ["1600000", "0000001"], header=header)
            path = self.root / ("block-%d.dat" % header)
            path.write_bytes(blob)
            parsed = breadth._parse_block_dat(path)
            self.assertEqual(parsed.get("沪深300"), ["1600000", "0000001"], "header=%d" % header)

    def test_block_dat_garbage_returns_empty(self):
        path = self.root / "bad.dat"
        path.write_bytes(b"\x00" * 40)
        self.assertEqual(breadth._parse_block_dat(path), {})


class CountCaliberTest(BreadthCase):
    def test_suspended_and_new_listing_excluded(self):
        codes = self.hs300(up=1, flat=1, down=2)
        # 停牌：最后一根停在上一交易日
        halted = code_of(90)
        write_day(self.tdx / "vipdoc" / "sh" / "lday" / ("sh%s.day" % halted[1:]),
                  [(20261219, 10, 10, 10, 10)])
        # 新股：只有当天一根
        fresh = code_of(91)
        write_day(self.tdx / "vipdoc" / "sh" / "lday" / ("sh%s.day" % fresh[1:]),
                  [(LAST_DAY, 10, 10, 10, 10)])
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.blocks({"沪深300": codes + [halted, fresh]})
        self.names({halted[1:]: "*ST测试", fresh[1:]: "新股测试"})

        self.scan()
        row = self.row(self.payload(), "000300")
        counts = row["counts"]
        self.assertEqual(counts["up"], 1)
        self.assertEqual(counts["flat"], 1)
        self.assertEqual(counts["down"], 2)
        self.assertEqual(counts["traded"], 4)
        self.assertEqual(counts["suspended"], 1)
        self.assertEqual(counts["no_prev"], 1)
        self.assertEqual(counts["members"], 6)
        self.assertEqual(counts["st"], 1)
        self.assertAlmostEqual(row["shares"]["down"], 0.5, places=4)

    def test_stock_missing_file_counted_separately(self):
        codes = self.hs300(up=1, flat=0, down=0)
        codes.append(code_of(95))  # 没有日线文件
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.blocks({"沪深300": codes})
        self.scan()
        counts = self.row(self.payload(), "000300")["counts"]
        self.assertEqual(counts["missing"], 1)
        self.assertEqual(counts["traded"], 1)


class ThresholdTest(BreadthCase):
    def _setup_ice(self, down: int, total_up: int = 1, last: float = 9.5, index_last: float = 3920.0):
        codes = self.hs300(up=total_up, flat=0, down=down)
        self.index_file("000300", "sh", 4000.0, index_last)
        self.blocks({"沪深300": codes})
        return codes

    def test_boundary_equality_triggers_both_conditions(self):
        # 4 家下跌 / 1 家上涨 → 下跌占比正好 80%；指数正好 -1.50%
        self._setup_ice(down=4, last=9.5, index_last=4000.0 * (1 - 0.015))
        self.scan()
        row = self.row(self.payload(), "000300")
        self.assertEqual(row["thresholds"]["ice"]["down_share_pct"], 75.0)
        self.assertEqual(row["thresholds"]["ice"]["index_pct"], -1.5)
        self.assertEqual(row["status"], breadth.STATUS_ICE)
        self.assertTrue(all(cond["ok"] for cond in row["conditions"]["ice"]))

    def test_count_condition_makes_both_required(self):
        self._setup_ice(down=4, index_last=4000.0 * (1 - 0.015))
        breadth.save_config(
            {"indices": [{"code": "000300", "ice": {"down_share": 75, "index_pct": -1.5, "down_count": 5}}]},
            override=self.cfg,
        )
        self.scan()
        row = self.row(self.payload(), "000300")
        # 家数 4 < 5，占比与指数都满足也不算冰点
        self.assertEqual(row["status"], breadth.STATUS_NORMAL)
        self.assertFalse(row["conditions"]["ice"][0]["ok"])

    def test_index_move_alone_does_not_trigger(self):
        # 指数跌 3%，但只有 1/5 下跌 → 不触发
        self._setup_ice(down=1, total_up=4, index_last=3880.0)
        self.scan()
        row = self.row(self.payload(), "000300")
        self.assertEqual(row["status"], breadth.STATUS_NORMAL)
        self.assertIn("仅命中", row["status_note"])

    def test_ratio_accepts_percent_input_and_clamps(self):
        saved = breadth.save_config(
            {"indices": [{"code": "000300", "ice": {"down_share": 88, "index_pct": -9}, "boil": {"up_share": 0.5, "index_pct": 1}}]},
            override=self.cfg,
        )
        item = saved["config"]["indices"][1]
        self.assertAlmostEqual(item["ice"]["down_share"], 0.88, places=4)
        self.assertEqual(item["ice"]["index_pct"], -9.0)
        self.assertAlmostEqual(item["boil"]["up_share"], 0.5, places=4)


class HistoryTest(BreadthCase):
    def test_switch_recorded_once_per_change(self):
        codes = self.hs300(up=1, flat=0, down=4)
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.blocks({"沪深300": codes})
        self.scan()
        history = breadth.read_history(self.cfg)
        self.assertEqual(len(history), 1)
        self.assertIsNone(history[0]["from"])
        self.assertEqual(history[0]["to"], breadth.STATUS_ICE)

        # 同状态再采一次：不重复记录
        self.scan()
        self.assertEqual(len(breadth.read_history(self.cfg)), 1)

        # 数据反转 → 记录一条 ice -> boil
        for index, code7 in enumerate(codes, start=1):
            self.stock(code7, 10.0, 10.6)
        self.index_file("000300", "sh", 4000.0, 4080.0)
        self.scan()
        history = breadth.read_history(self.cfg)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["from"], breadth.STATUS_ICE)
        self.assertEqual(history[0]["to"], breadth.STATUS_BOIL)
        self.assertEqual(history[0]["event"], breadth.EVENT_SWITCH)
        self.assertEqual(history[0]["reason"], breadth.REASON_REVERSE)

    def test_threshold_change_reevaluates_without_rescan(self):
        codes = self.hs300(up=1, flat=0, down=4)
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.blocks({"沪深300": codes})
        self.scan()
        self.assertEqual(self.row(self.payload(), "000300")["status"], breadth.STATUS_ICE)

        saved = breadth.save_config(
            {"indices": [{"code": "000300", "ice": {"down_share": 95, "index_pct": -1.5}}]},
            override=self.cfg,
        )
        changes = breadth.reevaluate_and_store(directory=self.cfg)
        # 事件式锁存：阈值收紧不会把已触发的冰点改回正常
        self.assertEqual(changes, [])
        payload = breadth.build_payload(directory=self.cfg, config_payload=saved)
        row = self.row(payload, "000300")
        self.assertEqual(row["status"], breadth.STATUS_ICE)
        self.assertIn("保持中", row["status_note"])

        # 手动解除后才回正常，并留一条 reason=manual 的解除记录
        result = breadth.manual_release(directory=self.cfg)
        self.assertEqual(result["changes"], 1)
        payload = breadth.build_payload(directory=self.cfg)
        self.assertEqual(self.row(payload, "000300")["status"], breadth.STATUS_NORMAL)
        history = breadth.read_history(self.cfg)
        self.assertEqual(history[0]["event"], breadth.EVENT_RELEASE)
        self.assertEqual(history[0]["reason"], breadth.REASON_MANUAL)


class LatchTest(BreadthCase):
    """事件式锁存：触发后保持、跨日不重置、反向解除、覆盖门槛、持久化。"""

    def ice_setup(self, down: int = 4, up: int = 1):
        codes = self.hs300(up=up, flat=0, down=down)
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.blocks({"沪深300": codes})
        return codes

    def test_hold_survives_next_day_without_retrigger(self):
        codes = self.ice_setup()
        self.scan()
        row = self.row(self.payload(), "000300")
        self.assertEqual(row["status"], breadth.STATUS_ICE)
        self.assertEqual(row["hold"]["since_date"], "2026-12-22")

        # 换日：全线平盘，涨跌条件都不满足，冰点仍要保持
        for code7 in codes:
            self.stock(code7, 10.0, 10.0, days=(20261222, 20261223))
        self.index_file("000300", "sh", 3920.0, 3920.0, days=(20261222, 20261223))
        self.scan(now=datetime(2026, 12, 23, 9, 35, tzinfo=TZ))

        row = self.row(self.payload(now=datetime(2026, 12, 23, 11, 35, tzinfo=TZ)), "000300")
        self.assertEqual(row["status"], breadth.STATUS_ICE)
        self.assertEqual(row["hold"]["since_date"], "2026-12-22")
        self.assertEqual(row["hold"]["cross_days"], 2)
        self.assertGreaterEqual(row["hold"]["duration_hours"], 18)
        self.assertIn("保持中", row["status_note"])
        # 同状态重复采集不写历史
        history = breadth.read_history(self.cfg)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["event"], breadth.EVENT_TRIGGER)
        self.assertEqual(history[0]["reason"], breadth.REASON_CONDITION)

    def test_latch_persisted_in_state_file(self):
        self.ice_setup()
        self.scan()
        state = breadth.read_snapshot(self.cfg)
        entry = state["latch"]["000300"]
        self.assertEqual(entry["state"], breadth.STATUS_ICE)
        self.assertEqual(entry["trigger"]["down_share"], 0.8)
        self.assertAlmostEqual(entry["trigger"]["index_pct"], -2.0, places=2)
        self.assertIsNone(entry["released_at"])
        # 「重启」= 重新读盘组装页面，锁存不丢
        row = self.row(breadth.build_payload(directory=self.cfg), "000300")
        self.assertEqual(row["status"], breadth.STATUS_ICE)

    def test_get_does_not_transition(self):
        codes = self.ice_setup()
        self.scan()
        # 行情反转，但 GET 只展示已落盘状态，不迁移、不留痕
        for code7 in codes:
            self.stock(code7, 10.0, 10.6)
        self.index_file("000300", "sh", 4000.0, 4080.0)
        row = self.row(self.payload(), "000300")
        self.assertEqual(row["status"], breadth.STATUS_ICE)
        self.assertEqual(len(breadth.read_history(self.cfg)), 1)
        # 采集一轮才切换
        self.scan()
        row = self.row(self.payload(), "000300")
        self.assertEqual(row["status"], breadth.STATUS_BOIL)
        history = breadth.read_history(self.cfg)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["event"], breadth.EVENT_SWITCH)

    def test_release_threshold_returns_normal(self):
        self.ice_setup(down=4, up=1)
        self.scan()
        self.assertEqual(self.row(self.payload(), "000300")["status"], breadth.STATUS_ICE)
        # 解除阈值：上涨占比 ≥ 15%（当前 20%），指数方向不设限
        breadth.save_config(
            {"indices": [{"code": "000300", "ice": {"down_share": 90},
                          "release": {"ice": {"up_share": 15, "index_pct": None}}}]},
            override=self.cfg,
        )
        changes = breadth.reevaluate_and_store(directory=self.cfg)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["event"], breadth.EVENT_RELEASE)
        self.assertEqual(changes[0]["reason"], breadth.REASON_RELEASE)
        row = self.row(self.payload(), "000300")
        self.assertEqual(row["status"], breadth.STATUS_NORMAL)

    def test_low_coverage_blocks_trigger_and_release(self):
        codes = self.hs300(up=1, flat=0, down=4)
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.blocks({"沪深300": codes})
        for code7 in codes[1:]:  # 只留 1 只有日线 → 覆盖 20%
            market = "sh" if code7[0] == "1" else "sz"
            (self.tdx / "vipdoc" / market / "lday" / ("%s%s.day" % (market, code7[1:]))).unlink()
        self.scan()
        row = self.row(self.payload(), "000300")
        self.assertEqual(row["status"], breadth.STATUS_NORMAL)
        self.assertFalse(row["ready"])
        self.assertIn("数据未就绪", row["status_note"])
        self.assertEqual(breadth.read_history(self.cfg), [])

        # 补齐行情触发冰点后再断供：不解除、不留痕，状态维持
        for code7 in codes[1:]:
            self.stock(code7, 10.0, 9.5)
        self.scan()
        self.assertEqual(self.row(self.payload(), "000300")["status"], breadth.STATUS_ICE)
        for code7 in codes[1:]:
            market = "sh" if code7[0] == "1" else "sz"
            (self.tdx / "vipdoc" / market / "lday" / ("%s%s.day" % (market, code7[1:]))).unlink()
        self.scan()
        row = self.row(self.payload(), "000300")
        self.assertEqual(row["status"], breadth.STATUS_ICE)
        self.assertFalse(row["ready"])
        self.assertEqual(len(breadth.read_history(self.cfg)), 1)

    def test_manual_release_all(self):
        codes = self.ice_setup()
        self.index_file("000016", "sh", 3000.0, 2940.0)
        self.blocks({"沪深300": codes, "上证50": codes})
        self.scan()
        self.assertEqual(breadth.read_snapshot(self.cfg)["latch"]["000300"]["state"], breadth.STATUS_ICE)
        result = breadth.manual_release(directory=self.cfg)
        self.assertEqual(result["changes"], 2)
        payload = breadth.build_payload(directory=self.cfg)
        self.assertEqual(self.row(payload, "000300")["status"], breadth.STATUS_NORMAL)
        self.assertEqual(self.row(payload, "000016")["status"], breadth.STATUS_NORMAL)
        releases = [item for item in breadth.read_history(self.cfg) if item["event"] == breadth.EVENT_RELEASE]
        self.assertEqual(len(releases), 2)
        self.assertEqual({item["reason"] for item in releases}, {breadth.REASON_MANUAL})


class DegradeTest(BreadthCase):
    def test_no_tdx_directory(self):
        result = self.scan(tdx=self.root / "missing")
        self.assertEqual(result["status"], "ok")
        payload = self.payload()
        self.assertEqual(payload["status"], "unavailable")
        self.assertEqual(payload["degraded"], "data_unavailable")
        self.assertEqual(len(payload["indices"]), 6)
        self.assertTrue(all(row["status"] == breadth.STATUS_UNKNOWN for row in payload["indices"]))

    def test_partial_indices(self):
        codes = self.hs300(up=1, flat=0, down=4, )
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.index_file("000016", "sh", 3000.0, 3060.0)
        self.blocks({"沪深300": codes, "上证50": codes[:2]})
        self.scan()
        payload = self.payload()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(self.row(payload, "000300")["status"], breadth.STATUS_ICE)
        self.assertEqual(self.row(payload, "000016")["status"], breadth.STATUS_NORMAL)
        unknown = [row for row in payload["indices"] if row["status"] == breadth.STATUS_UNKNOWN]
        self.assertEqual(len(unknown), 4)
        self.assertEqual(payload["summary"]["ice"], 1)

    def test_no_constituent_list(self):
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.scan()
        payload = self.payload()
        row = self.row(payload, "000300")
        self.assertEqual(row["status"], breadth.STATUS_UNKNOWN)
        self.assertIn("指数涨跌幅或成分股家数缺失", row["status_note"])
        self.assertTrue(any("成分股名单" in item for item in payload["warnings"]))
        self.assertIsNotNone(row["index_pct"])

    def test_config_missing_uses_defaults(self):
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.blocks({"沪深300": self.hs300(up=1, flat=0, down=4)})
        payload = self.payload()
        self.assertEqual(payload["config"]["source"], "default")
        self.assertTrue(any("配置文件不存在" in item for item in payload["warnings"]))
        self.assertAlmostEqual(self.row(payload, "000300")["thresholds"]["ice"]["down_share_pct"], 75.0)

    def test_config_corrupt_falls_back(self):
        self.cfg.mkdir(parents=True, exist_ok=True)
        (self.cfg / breadth.CONFIG_FILENAME).write_text("{not json", encoding="utf-8")
        payload = self.payload()
        self.assertEqual(payload["config"]["source"], "invalid")
        self.assertEqual(payload["degraded"], "config_invalid")
        self.assertEqual(len(payload["indices"]), 6)

    def test_state_file_corrupt_is_ignored(self):
        self.cfg.mkdir(parents=True, exist_ok=True)
        (self.cfg / breadth.STATE_FILENAME).write_text("中文但不是 JSON", encoding="utf-8")
        payload = self.payload()
        self.assertEqual(payload["status"], "empty")
        self.assertEqual(len(payload["indices"]), 6)

    def test_freshness_marks_stale_eod_during_session(self):
        old_days = (20261218, 20261219)
        codes = []
        for index, last in ((1, 9.5), (2, 9.5), (3, 9.5), (4, 9.5), (5, 10.5)):
            code7 = code_of(index)
            self.stock(code7, 10.0, last, days=old_days)
            codes.append(code7)
        self.index_file("000300", "sh", 4000.0, 3920.0, days=old_days)
        self.blocks({"沪深300": codes})

        intraday = datetime(2026, 12, 22, 10, 0, tzinfo=TZ)
        self.scan(now=intraday)
        payload = self.payload(now=intraday)
        self.assertTrue(payload["freshness"]["is_stale"])
        self.assertIn("非实时", payload["freshness"]["label"])

        # 换成当日日线、收盘后采集：标为今日收盘，不再算“落后”
        for index, last in ((1, 9.5), (2, 9.5), (3, 9.5), (4, 9.5), (5, 10.5)):
            self.stock(code_of(index), 10.0, last)
        self.index_file("000300", "sh", 4000.0, 3920.0)
        self.scan(now=datetime(2026, 12, 22, 15, 30, tzinfo=TZ))
        payload = self.payload()
        self.assertFalse(payload["freshness"]["is_stale"])
        self.assertEqual(payload["freshness"]["quote_mode"], "eod_today")

    def test_save_config_rejects_bad_payload(self):
        for bad in ({}, {"indices": "x"}, {"indices": [{"code": "999999"}]}, {"foo": 1}):
            with self.assertRaises(breadth.ConfigError):
                breadth.save_config(bad, override=self.cfg)

    def test_config_written_only_under_config_dir(self):
        breadth.save_config({"indices": [{"code": "000300", "ice": {"down_share": 80}}]}, override=self.cfg)
        files = {path.name for path in self.cfg.iterdir()}
        self.assertIn(breadth.CONFIG_FILENAME, files)
        self.assertNotIn("trader_state.db", files)
        for path in self.cfg.iterdir():
            self.assertTrue(path.name.startswith("breadth."), path.name)


class WebApiTest(BreadthCase):
    """接口层：降级形状、本机限制、配置只写 config/，且不依赖状态库。"""

    def setUp(self):
        super().setUp()
        for name in ("fastapi", "httpx"):
            if importlib.util.find_spec(name) is None:  # pragma: no cover - 依赖缺失时跳过
                self.skipTest("需要 %s" % name)
        self.db_path = str(self.root / "absent.db")

    def _client(self, loopback: bool = True):
        from fastapi.testclient import TestClient

        from readside.webapp import create_app

        app = create_app(self.db_path, start_broadcaster=False, breadth_dir=str(self.cfg))
        if loopback:
            return TestClient(app, client=("127.0.0.1", 50000))
        return TestClient(app, client=("10.1.2.3", 50000))

    def test_get_breadth_without_data(self):
        with self._client() as client:
            body = client.get("/api/breadth").json()
        self.assertEqual(body["status"], "empty")
        self.assertEqual(body["degraded"], "no_data")
        self.assertEqual(len(body["indices"]), 6)
        self.assertFalse(os.path.exists(self.db_path), "市场温度不应该创建状态库")

    def test_post_config_loopback_only(self):
        with self._client(loopback=False) as client:
            response = client.post("/api/breadth/config", json={"indices": []})
        self.assertEqual(response.status_code, 403)
        self.assertFalse((self.cfg / breadth.CONFIG_FILENAME).exists())

    def test_post_config_saves_and_returns_payload(self):
        body = {"indices": [{"code": "000300", "ice": {"down_share": 90, "index_pct": -1.2}}]}
        with self._client() as client:
            response = client.post("/api/breadth/config", json=body)
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["data"]["config"]["source"], "file")
        row = [item for item in result["data"]["indices"] if item["code"] == "000300"][0]
        self.assertEqual(row["thresholds"]["ice"]["down_share_pct"], 90.0)
        self.assertEqual(row["thresholds"]["ice"]["index_pct"], -1.2)
        self.assertTrue((self.cfg / breadth.CONFIG_FILENAME).is_file())

    def test_post_config_rejects_bad_body(self):
        with self._client() as client:
            bad_type = client.post("/api/breadth/config", json={"indices": "oops"})
            bad_code = client.post("/api/breadth/config", json={"indices": [{"code": "123456"}]})
        self.assertEqual(bad_type.status_code, 400)
        self.assertEqual(bad_code.status_code, 400)
        self.assertFalse((self.cfg / breadth.CONFIG_FILENAME).exists())

    def test_refresh_returns_payload_and_marks_bad_tdx(self):
        with self._client() as client:
            body = client.post("/api/breadth/refresh").json()
        self.assertIn(body["status"], ("ok", "throttled", "busy"))
        self.assertIn("data", body)
        self.assertEqual(len(body["data"]["indices"]), 6)

    def test_get_config_view(self):
        with self._client() as client:
            body = client.get("/api/breadth/config").json()
        self.assertEqual(len(body["indices"]), 6)
        self.assertEqual(body["meta"]["source"], "default")
        self.assertIn("defaults", body["indices"][0])


if __name__ == "__main__":
    unittest.main()
