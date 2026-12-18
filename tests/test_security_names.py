# -*- coding: utf-8 -*-
"""证券名称缓存与只读侧回落单测。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest

from readside.db import read_only
from readside.webdata import build_positions_payload
from security_names import (
    build_meta,
    display_name,
    merge_names,
    names_from_meta,
    normalize_records,
)
from tests import fixtures


class SecurityNamesHelperTest(unittest.TestCase):
    def test_names_from_meta_handles_missing_and_old_shape(self):
        self.assertEqual(names_from_meta(None), {})
        self.assertEqual(names_from_meta("broken"), {})
        self.assertEqual(names_from_meta({"names": {"shse.600000": " 浦发银行 "}}),
                         {"SHSE.600000": "浦发银行"})
        # 兼容早期扁平 {symbol: name}
        self.assertEqual(names_from_meta({"SZSE.000001": "平安银行"}),
                         {"SZSE.000001": "平安银行"})

    def test_normalize_records_accepts_dict_and_object(self):
        class Item(object):
            symbol = "SHSE.600000"
            sec_name = "浦发银行"

        names = normalize_records(
            [
                {"symbol": "SZSE.000001", "sec_name": "平安银行"},
                {"symbol": "SHSE.600519", "name": "贵州茅台"},
                {"symbol": "SHSE.601318", "info": {"sec_name": "中国平安"}},
                {"symbol": "SHSE.600000", "sec_name": "  "},
                Item(),
            ]
        )
        self.assertEqual(names["SZSE.000001"], "平安银行")
        self.assertEqual(names["SHSE.600519"], "贵州茅台")
        self.assertEqual(names["SHSE.601318"], "中国平安")
        self.assertEqual(names["SHSE.600000"], "浦发银行")

    def test_merge_and_build_meta_keep_old_names(self):
        merged = merge_names({"SHSE.600000": "旧名"}, {"SHSE.600000": "新名",
                                                     "SZSE.000001": ""})
        self.assertEqual(merged, {"SHSE.600000": "新名"})
        payload = build_meta(
            ["SHSE.600000", "SZSE.000001"],
            {"SHSE.600000": "浦发银行"},
            {},
            "2026-12-18",
            "2026-12-18 09:15:00",
        )
        self.assertEqual(payload["names"], {"SHSE.600000": "浦发银行"})
        self.assertEqual(payload["missing"], 1)
        self.assertEqual(payload["date"], "2026-12-18")

    def test_display_name_never_blank(self):
        self.assertEqual(display_name("SHSE.600000", "浦发银行"), "浦发银行")
        self.assertEqual(display_name("SHSE.600000", ""), "SHSE.600000（未同步）")
        self.assertEqual(display_name("", None), "—")


class PositionsPayloadNameTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "state.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _write_names(self, payload):
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO meta(key, value, updated_at) VALUES(?,?,?)",
            ("security_names", json.dumps(payload, ensure_ascii=False), "2026-06-22 09:15:00"),
        )
        conn.commit()
        conn.close()

    def test_payload_uses_cached_names_and_falls_back(self):
        fixtures.make_db(self.db)
        self._write_names({"names": {"600000": "浦发银行"}})
        with read_only(self.db) as conn:
            payload = build_positions_payload(conn, trade_date="2026-06-22")

        rows = {row["symbol"]: row for row in payload["positions"]}
        self.assertEqual(rows["600000"]["name"], "浦发银行")
        self.assertEqual(rows["600000"]["name_display"], "浦发银行")
        self.assertIsNone(rows["000001"]["name"])
        self.assertEqual(rows["000001"]["name_display"], "000001（未同步）")
        self.assertEqual(payload["names"], {"600000": "浦发银行"})

    def test_old_db_without_name_key_still_works(self):
        fixtures.make_db(self.db)
        with read_only(self.db) as conn:
            payload = build_positions_payload(conn, trade_date="2026-06-22")
        self.assertTrue(payload["positions"])
        self.assertTrue(all(row["name"] is None for row in payload["positions"]))
        self.assertTrue(payload["positions"][0]["name_display"].endswith("（未同步）"))


if __name__ == "__main__":
    unittest.main()
