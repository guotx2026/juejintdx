# -*- coding: utf-8 -*-
"""pool_cli 请求通道与 tdx_blocks 删除成分单测。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import tdx_blocks
from pool_ops import REQUEST_KEY
from state_store import Store

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "pool_cli.py"


def run_script(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )


class PoolCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "state.db"
        store = Store(str(self.db), seed=False)
        store.upsert_pool(
            {
                "pool_name": "池A",
                "max_symbols": 3,
                "buy_amount": 10000.0,
                "take_profit": 0.08,
                "stop_loss": 0.04,
                "blk_file": "A.blk",
            }
        )
        store.close()
        self.blk = self.dir / "A.blk"
        self.blk.write_bytes("1600000\r\n0000001\r\n".encode("ascii"))
        conn = sqlite3.connect(str(self.db))
        conn.execute(
            "INSERT INTO meta(key, value, updated_at) VALUES(?,?,?)",
            ("tdx_dir", json.dumps(str(self.dir)), "2026-12-18 09:00:00"),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _query_pool(self):
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        try:
            return dict(
                conn.execute("SELECT * FROM pools WHERE pool_name='池A'").fetchone()
            )
        finally:
            conn.close()

    def _request(self):
        conn = sqlite3.connect(str(self.db))
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?", (REQUEST_KEY,)
            ).fetchone()
            return json.loads(row[0]) if row else None
        finally:
            conn.close()

    def _json(self, result: subprocess.CompletedProcess) -> dict:
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def test_list_reads_params_and_blk_members(self):
        payload = self._json(run_script("list", "--symbols", "--db", str(self.db)))
        self.assertEqual(payload["status"], "ok")
        pool = payload["pools"][0]
        self.assertEqual(pool["pool_name"], "池A")
        self.assertEqual(pool["blk_member_count"], 2)
        self.assertEqual(pool["blk_members"], ["SHSE.600000", "SZSE.000001"])

    def test_update_only_writes_request_not_pools_table(self):
        payload = self._json(
            run_script(
                "update",
                "--pool",
                "池A",
                "--max-symbols",
                "5",
                "--take-profit",
                "8%",
                "--db",
                str(self.db),
            )
        )
        self.assertEqual(payload["status"], "submitted")
        self.assertEqual(payload["request"]["action"], "update")
        self.assertEqual(payload["request"]["params"]["max_symbols"], 5)
        self.assertAlmostEqual(payload["request"]["params"]["take_profit"], 0.08)

        # 参数表必须保持原值，证明没有绕过策略直接改表
        self.assertEqual(self._query_pool()["max_symbols"], 3)
        self.assertEqual(self._request()["params"]["max_symbols"], 5)

    def test_add_normalizes_symbols(self):
        payload = self._json(
            run_script(
                "add",
                "--pool",
                "池A",
                "--symbol",
                "600000",
                "--symbol",
                "szse.000002",
                "--db",
                str(self.db),
            )
        )
        self.assertEqual(payload["request"]["action"], "add")
        self.assertEqual(
            payload["request"]["symbols"], ["SHSE.600000", "SZSE.000002"]
        )
        self.assertEqual(self._query_pool()["max_symbols"], 3)

    def test_remove_writes_request(self):
        payload = self._json(
            run_script(
                "remove", "--pool", "池A", "--symbol", "000001", "--db", str(self.db)
            )
        )
        self.assertEqual(payload["request"]["action"], "remove")
        self.assertEqual(payload["request"]["symbols"], ["SZSE.000001"])

    def test_update_missing_pool_requires_create(self):
        result = run_script(
            "update", "--pool", "池C", "--max-symbols", "2", "--db", str(self.db)
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--create", result.stdout)
        self.assertIsNone(self._request())

    def test_create_sets_allow_create(self):
        payload = self._json(
            run_script(
                "update",
                "--pool",
                "池C",
                "--create",
                "--max-symbols",
                "2",
                "--db",
                str(self.db),
            )
        )
        self.assertTrue(payload["request"]["allow_create"])
        self.assertEqual(payload["request"]["params"]["max_symbols"], 2)

    def test_invalid_ratio_is_rejected_before_write(self):
        result = run_script(
            "update", "--pool", "池A", "--stop-loss", "120%", "--db", str(self.db)
        )
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(self._request())


class TdxRemoveSymbolsTest(unittest.TestCase):
    def test_remove_keeps_other_lines_and_crlf(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "A.blk"
            path.write_bytes("1600000\r\n0000001\r\n0000002\r\n".encode("ascii"))
            removed = tdx_blocks.remove_symbols(path, ["SHSE.600000", "SZSE.000002"])
            self.assertEqual(removed, 2)
            self.assertEqual(path.read_bytes(), "0000001\r\n".encode("ascii"))
            self.assertEqual(tdx_blocks.remove_symbols(path, [" SHSE.600001 "]), 0)


if __name__ == "__main__":
    unittest.main()
