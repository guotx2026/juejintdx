# -*- coding: utf-8 -*-
"""只读连接与 schema 探测单测。"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from readside.db import (
    READ_BUSY_TIMEOUT_MS,
    connect_ro,
    schema_status,
    sqlite_uri,
)
from readside.service import ReadOnlyStore
from tests import fixtures


class ReadOnlyConnectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = fixtures.make_db(os.path.join(self.tmp.name, "state.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_uri_uses_mode_ro(self):
        self.assertIn("mode=ro", sqlite_uri(self.db))

    def test_connection_is_query_only_and_busy_timeout_200ms(self):
        conn = connect_ro(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("PRAGMA busy_timeout").fetchone()[0],
                READ_BUSY_TIMEOUT_MS,
            )
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('x', 'y')"
                )
        finally:
            conn.close()

    def test_missing_database_returns_unavailable_not_exception(self):
        store = ReadOnlyStore(os.path.join(self.tmp.name, "missing.db"))
        result = store.equity_view()
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("数据不可读", result["message"])
        self.assertEqual(result["rows"], [])
        store.close()

    def test_schema_status_ok(self):
        conn = connect_ro(self.db)
        try:
            status = schema_status(conn)
        finally:
            conn.close()
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["missing_tables"], [])
        self.assertEqual(status["missing_columns"], {})

    def test_schema_status_detects_missing_cash_flows(self):
        db = fixtures.make_db(
            os.path.join(self.tmp.name, "old.db"),
            with_cash_flows=False,
        )
        conn = connect_ro(db)
        try:
            status = schema_status(conn)
        finally:
            conn.close()
        self.assertEqual(status["status"], "not_upgraded")
        self.assertIn("cash_flows", status["missing_tables"])


if __name__ == "__main__":
    unittest.main()
