# -*- coding: utf-8 -*-
"""选股页自动导入：配置、节流、单飞、失败保留、成功刷新、并发。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from readside import picks_refresh
from readside.picks_refresh import ImportLock, lock_path, refresh_picks, resolve_config
from tests.fixtures import make_db

try:  # 只读 Web 依赖只在独立 venv 里安装
    from fastapi.testclient import TestClient
    from readside.webapp import create_app
except ModuleNotFoundError:  # pragma: no cover - 无 Web 依赖时跳过
    TestClient = None
    create_app = None

ENV_KEYS = ("PICKER_DIR", "PICKER_TDX", "PICKER_AUTO_IMPORT")


def _write_blk(path: Path, codes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\r\n".join("1" + code for code in codes) + "\r\n", encoding="ascii")


def _make_sources(root: Path):
    """造最小来源目录：选股输出 ebk + blocknew blk + ZTHC.blk。"""
    picker = root / "picker"
    tdx = root / "tdx"
    output = picker / "选股输出"
    output.mkdir(parents=True)
    (output / "5_关注池.ebk").write_text(
        "1|0|0|\r\n1600000\r\n1000001\r\n", encoding="ascii"
    )
    _write_blk(picker / "ZTHC.blk", ["600519"])
    blocknew = tdx / "T0002" / "blocknew"
    _write_blk(blocknew / "GZCH.blk", ["600000"])
    _write_blk(blocknew / "HXCB.blk", ["000002"])
    return picker, tdx


def _env(picker: Path, tdx: Path, **extra) -> dict:
    env = {key: value for key, value in os.environ.items() if key not in ENV_KEYS}
    env.update(
        {
            "PICKER_DIR": str(picker),
            "PICKER_TDX": str(tdx),
            "PICKER_AUTO_IMPORT": "1",
        }
    )
    env.update(extra)
    return env


def _picks_count(db_path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='stock_picks'"
        ).fetchone()
        if not row or not row[0]:
            return 0
        return int(conn.execute("SELECT COUNT(*) FROM stock_picks").fetchone()[0])
    finally:
        conn.close()


class _Base(unittest.TestCase):
    def setUp(self):
        if TestClient is None:
            self.skipTest("未安装 fastapi/httpx，跳过选股自动导入接口测试")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        self.addCleanup(self._restore_env)
        for key in ENV_KEYS:
            os.environ.pop(key, None)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def use_env(self, picker: Path, tdx: Path, **extra) -> dict:
        env = _env(picker, tdx, **extra)
        for key in ENV_KEYS:
            os.environ[key] = env[key]
        return env

    def client(self, db_path, host: str = "127.0.0.1") -> TestClient:
        app = create_app(db_path, start_broadcaster=False)
        return TestClient(app, client=(host, 50000))


class ConfigTest(_Base):
    def test_defaults_and_switch(self):
        defaults = resolve_config({})
        self.assertTrue(defaults["enabled"])
        self.assertTrue(defaults["picker_dir"].endswith("自动选股"))
        self.assertTrue(defaults["tdx_dir"].lower().endswith("new_tdx"))

        off = resolve_config({"PICKER_AUTO_IMPORT": "0"})
        self.assertFalse(off["enabled"])


class RefreshApiTest(_Base):
    def test_missing_config_returns_skipped(self):
        db_path = make_db(self.root / "state.db")
        with self.client(db_path) as client:
            data = client.post("/api/picks/refresh").json()
        self.assertEqual(data["status"], "skipped")
        self.assertEqual(data["imported"], 0)
        self.assertIn("PICKER_DIR", data["message"])

    def test_switch_off_returns_skipped(self):
        picker, tdx = _make_sources(self.root)
        self.use_env(picker, tdx, PICKER_AUTO_IMPORT="0")
        db_path = make_db(self.root / "state.db")
        with self.client(db_path) as client:
            data = client.post("/api/picks/refresh").json()
        self.assertEqual(data["status"], "skipped")
        self.assertIn("关闭", data["message"])
        self.assertEqual(_picks_count(db_path), 0)

    def test_query_path_is_ignored(self):
        """接口不接受路径参数：即使 query 带了目录，也只看环境变量。"""
        picker, tdx = _make_sources(self.root)
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        db_path = make_db(self.root / "state.db")
        with self.client(db_path) as client:
            data = client.post(
                "/api/picks/refresh?dir=%s&tdx=%s" % (picker, tdx)
            ).json()
        self.assertEqual(data["status"], "skipped")

    def test_non_loopback_is_forbidden(self):
        db_path = make_db(self.root / "state.db")
        with self.client(db_path, host="10.1.2.3") as client:
            response = client.post("/api/picks/refresh")
        self.assertEqual(response.status_code, 403)
        self.assertIn("本机", response.json()["message"])

    def test_success_imports_and_reads_back(self):
        picker, tdx = _make_sources(self.root)
        self.use_env(picker, tdx)
        db_path = make_db(self.root / "state.db")
        with self.client(db_path) as client:
            data = client.post("/api/picks/refresh").json()
            self.assertEqual(data["status"], "ok", data)
            self.assertGreaterEqual(data["imported"], 1)
            self.assertIsInstance(data["duration_ms"], int)
            self.assertIn("导入", data["message"])
            self.assertGreaterEqual(_picks_count(db_path), 1)

            picks = client.get("/api/picks?batch=funnel").json()
            self.assertEqual(picks["status"], "ok")
            self.assertGreaterEqual(picks["count"], 1)
            self.assertIn("600000", {item["code"] for item in picks["picks"]})

    def test_throttle_cached_and_mtime_bypass(self):
        picker, tdx = _make_sources(self.root)
        self.use_env(picker, tdx)
        db_path = make_db(self.root / "state.db")
        with self.client(db_path) as client:
            first = client.post("/api/picks/refresh").json()
            self.assertEqual(first["status"], "ok")
            second = client.post("/api/picks/refresh").json()
            self.assertEqual(second["status"], "cached")
            self.assertGreaterEqual(second["duration_ms"], 0)

            target = picker / "选股输出" / "5_关注池.ebk"
            stat = target.stat()
            os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
            third = client.post("/api/picks/refresh").json()
            self.assertEqual(third["status"], "ok", third)

    def test_busy_when_lock_held(self):
        picker, tdx = _make_sources(self.root)
        self.use_env(picker, tdx)
        db_path = make_db(self.root / "state.db")
        lock = ImportLock(lock_path(str(db_path)))
        self.assertTrue(lock.acquire())
        try:
            with self.client(db_path) as client:
                data = client.post("/api/picks/refresh").json()
        finally:
            lock.release()
        self.assertEqual(data["status"], "busy")
        self.assertEqual(data["imported"], 0)

    def test_import_failure_keeps_existing_data(self):
        picker, tdx = _make_sources(self.root)
        self.use_env(picker, tdx)
        db_path = make_db(self.root / "state.db")
        with self.client(db_path) as client:
            self.assertEqual(client.post("/api/picks/refresh").json()["status"], "ok")
            before = client.get("/api/picks?batch=funnel").json()
            self.assertGreaterEqual(before["count"], 1)

            target = picker / "选股输出" / "5_关注池.ebk"
            stat = target.stat()
            os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))

            def failing_runner(cmd, child_env, timeout):
                class Completed:
                    returncode = 2
                    stdout = ""
                    stderr = "simulated import failure"

                return Completed()

            with mock.patch.object(picks_refresh, "_run_subprocess", failing_runner):
                data = client.post("/api/picks/refresh").json()
            self.assertEqual(data["status"], "error")
            self.assertIn("simulated import failure", data["message"])
            self.assertEqual(data["imported"], 0)

            after = client.get("/api/picks?batch=funnel").json()
            self.assertEqual(after["status"], "ok")
            self.assertEqual(after["count"], before["count"])


    def test_parses_prefixed_json_output(self):
        """子进程 stdout 有日志前缀 / 嵌套对象时仍取顶层结果。"""
        picker, tdx = _make_sources(self.root)
        self.use_env(picker, tdx)
        db_path = make_db(self.root / "state.db")

        def runner(cmd, child_env, timeout):
            class Completed:
                returncode = 0
                stdout = "warning line\n" + json.dumps(
                    {
                        "status": "ok",
                        "records_parsed": 3,
                        "rows_added": 2,
                        "rows_updated": 1,
                        "funnel_snapshot": {"candidate": 3},
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                stderr = ""

            return Completed()

        with self.client(db_path) as client:
            with mock.patch.object(picks_refresh, "_run_subprocess", runner):
                data = client.post("/api/picks/refresh").json()
        self.assertEqual(data["status"], "ok", data)
        self.assertEqual(data["imported"], 3)
        self.assertIn("新增 2", data["message"])


class ConcurrentTest(_Base):
    def test_one_wins_one_busy(self):
        picker, tdx = _make_sources(self.root)
        env = self.use_env(picker, tdx)
        db_path = make_db(self.root / "state.db")

        def slow_runner(cmd, child_env, timeout):
            time.sleep(0.4)

            class Completed:
                returncode = 0
                stdout = json.dumps(
                    {"status": "ok", "records_parsed": 1, "rows_added": 1, "rows_updated": 0}
                )
                stderr = ""

            return Completed()

        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait(timeout=5)
            results.append(refresh_picks(str(db_path), env=env, runner=slow_runner))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(sorted(item["status"] for item in results), ["busy", "ok"])


if __name__ == "__main__":
    unittest.main()
