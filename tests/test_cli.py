# -*- coding: utf-8 -*-
"""cash_flows migration 与登记 CLI 单测。"""

from __future__ import annotations

import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from readside.service import ReadOnlyStore
from tests import fixtures

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "cash_flow_cli.py"
MIGRATE = ROOT / "scripts" / "migrate_cash_flows.py"


def run_script(script: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )


def write_csv(path: Path, rows: list[dict], fieldnames=None) -> Path:
    fieldnames = fieldnames or ["trade_date", "direction", "amount", "note", "source"]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def query(db: Path, sql: str, params=()):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "state.db"

    def tearDown(self):
        self.tmp.cleanup()

    def make_old_db(self) -> Path:
        fixtures.make_db(self.db, with_cash_flows=False)
        return self.db

    def migrate(self) -> dict:
        result = run_script(MIGRATE, "--db", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return run_script(CLI, *args)


class MigrationTest(CliTestBase):
    def test_migrate_creates_table_and_is_idempotent(self):
        self.make_old_db()
        first = self.migrate()
        self.assertEqual(first["status"], "ok")
        self.assertFalse(first["cash_flows_existed"])
        self.assertIn("source_ref", first["columns"])
        self.assertIn("deleted_at", first["columns"])

        second = self.migrate()
        self.assertEqual(second["status"], "ok")
        self.assertTrue(second["cash_flows_existed"])
        self.assertEqual(second["added_columns"], [])

    def test_migrate_can_create_missing_database_file(self):
        db = Path(self.tmp.name) / "fresh.db"
        result = run_script(MIGRATE, "--db", str(db))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(db.exists())
        payload = json.loads(result.stdout)
        self.assertTrue(payload["created_db"])


class ImportTest(CliTestBase):
    def setUp(self):
        super().setUp()
        self.make_old_db()
        self.migrate()
        self.csv = write_csv(
            Path(self.tmp.name) / "flows.csv",
            [
                {
                    "trade_date": "2026-06-18",
                    "direction": "DEPOSIT",
                    "amount": "50000",
                    "note": "初始入金",
                    "source": "manual",
                },
                {
                    "trade_date": "2026-06-19",
                    "direction": "WITHDRAW",
                    "amount": "30000",
                    "note": "部分出金",
                    "source": "manual",
                },
            ],
        )

    def backup_files(self):
        return sorted(Path(self.tmp.name).glob("state.db.bak.*"))

    def test_dry_run_does_not_write_or_backup(self):
        result = self.run_cli("import", "--csv", str(self.csv), "--db", str(self.db), "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["rows_would_add"], 2)
        self.assertIsNone(payload["backup"])
        self.assertEqual(payload["dates"]["2026-06-18"]["cum_net_flow_after"], 50000.0)
        self.assertEqual(payload["dates"]["2026-06-19"]["cum_net_flow_after"], 20000.0)

        self.assertEqual(query(self.db, "SELECT COUNT(*) FROM cash_flows")[0][0], 0)
        self.assertEqual(
            query(self.db, "SELECT COUNT(*) FROM meta WHERE key LIKE 'cash_flow_check:%'")[0][0],
            0,
        )
        self.assertEqual(self.backup_files(), [])

    def test_import_writes_backup_and_check_marker(self):
        result = self.run_cli("import", "--csv", str(self.csv), "--db", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["rows_added"], 2)
        self.assertEqual(payload["rows_skipped"], 0)
        backup = Path(payload["backup"])
        self.assertTrue(backup.is_file())
        # 备份必须发生在写入之前
        self.assertEqual(query(backup, "SELECT COUNT(*) FROM cash_flows")[0][0], 0)

        self.assertEqual(query(self.db, "SELECT COUNT(*) FROM cash_flows")[0][0], 2)
        marker_0618 = json.loads(
            query(
                self.db,
                "SELECT value FROM meta WHERE key='cash_flow_check:2026-06-18'",
            )[0][0]
        )
        self.assertEqual(marker_0618["rows"], 1)
        self.assertEqual(marker_0618["cum_net_flow"], 50000.0)
        self.assertEqual(marker_0618["base_date"], "2026-06-17")
        self.assertTrue(marker_0618["checked_at"])
        marker_0619 = json.loads(
            query(
                self.db,
                "SELECT value FROM meta WHERE key='cash_flow_check:2026-06-19'",
            )[0][0]
        )
        self.assertEqual(marker_0619["rows"], 1)
        self.assertEqual(marker_0619["cum_net_flow"], 20000.0)

        with ReadOnlyStore(self.db) as store:
            check = store.cash_flow_check("2026-06-19")
        self.assertEqual(check["verification"], "verified")
        self.assertEqual(check["status"], "ok")

    def test_reimport_is_idempotent_by_source_ref(self):
        first = self.run_cli("import", "--csv", str(self.csv), "--db", str(self.db))
        self.assertEqual(first.returncode, 0)
        second = self.run_cli("import", "--csv", str(self.csv), "--db", str(self.db))
        self.assertEqual(second.returncode, 0, second.stderr or second.stdout)
        payload = json.loads(second.stdout)
        self.assertEqual(payload["rows_added"], 0)
        self.assertEqual(payload["rows_skipped"], 2)
        self.assertEqual(query(self.db, "SELECT COUNT(*) FROM cash_flows")[0][0], 2)
        self.assertEqual(len(self.backup_files()), 2)

    def test_invalid_amount_aborts_without_writes(self):
        bad = write_csv(
            Path(self.tmp.name) / "bad_amount.csv",
            [
                {
                    "trade_date": "2026-06-18",
                    "direction": "DEPOSIT",
                    "amount": "-5",
                    "note": "",
                    "source": "manual",
                }
            ],
        )
        result = self.run_cli("import", "--csv", str(bad), "--db", str(self.db))
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "error")
        self.assertIn("amount", payload["message"])
        self.assertEqual(query(self.db, "SELECT COUNT(*) FROM cash_flows")[0][0], 0)
        self.assertEqual(self.backup_files(), [])
        self.assertEqual(
            query(self.db, "SELECT COUNT(*) FROM meta WHERE key LIKE 'cash_flow_check:%'")[0][0],
            0,
        )

    def test_invalid_direction_aborts(self):
        bad = write_csv(
            Path(self.tmp.name) / "bad_direction.csv",
            [
                {
                    "trade_date": "2026-06-18",
                    "direction": "BUY",
                    "amount": "10",
                    "note": "",
                    "source": "manual",
                }
            ],
        )
        result = self.run_cli("import", "--csv", str(bad), "--db", str(self.db))
        self.assertEqual(result.returncode, 2)
        self.assertIn("direction", json.loads(result.stdout)["message"])

    def test_same_csv_row_is_deduped_before_write(self):
        duplicate = write_csv(
            Path(self.tmp.name) / "duplicate.csv",
            [
                {
                    "trade_date": "2026-06-18",
                    "direction": "DEPOSIT",
                    "amount": "100",
                    "note": "同一笔",
                    "source": "manual",
                },
                {
                    "trade_date": "2026-06-18",
                    "direction": "DEPOSIT",
                    "amount": "100",
                    "note": "同一笔",
                    "source": "manual",
                },
            ],
        )
        result = self.run_cli("import", "--csv", str(duplicate), "--db", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["rows_added"], 1)
        self.assertEqual(payload["file_duplicate_skipped"], 1)
        self.assertEqual(query(self.db, "SELECT COUNT(*) FROM cash_flows")[0][0], 1)

    def test_explicit_source_ref_is_idempotent(self):
        csv_path = write_csv(
            Path(self.tmp.name) / "explicit.csv",
            [
                {
                    "trade_date": "2026-06-18",
                    "direction": "DEPOSIT",
                    "amount": "100",
                    "note": "指定 ref",
                    "source": "manual",
                    "source_ref": "bank:20260618-001",
                }
            ],
            fieldnames=[
                "trade_date",
                "direction",
                "amount",
                "note",
                "source",
                "source_ref",
            ],
        )
        first = self.run_cli("import", "--csv", str(csv_path), "--db", str(self.db))
        self.assertEqual(json.loads(first.stdout)["rows_added"], 1)
        second = self.run_cli("import", "--csv", str(csv_path), "--db", str(self.db))
        self.assertEqual(json.loads(second.stdout)["rows_added"], 0)
        self.assertEqual(
            query(
                self.db,
                "SELECT COUNT(*) FROM cash_flows WHERE source_ref='bank:20260618-001'",
            )[0][0],
            1,
        )

    def test_check_marker_counts_same_date_rows_and_ignores_pre_base_flow(self):
        csv_path = write_csv(
            Path(self.tmp.name) / "same_date.csv",
            [
                {
                    "trade_date": "2026-06-16",
                    "direction": "DEPOSIT",
                    "amount": "999",
                    "note": "基准日前",
                    "source": "manual",
                },
                {
                    "trade_date": "2026-06-18",
                    "direction": "DEPOSIT",
                    "amount": "100",
                    "note": "同日入金",
                    "source": "manual",
                },
                {
                    "trade_date": "2026-06-18",
                    "direction": "WITHDRAW",
                    "amount": "40",
                    "note": "同日部分出金",
                    "source": "manual",
                },
            ],
        )
        result = self.run_cli("import", "--csv", str(csv_path), "--db", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        marker = json.loads(
            query(
                self.db,
                "SELECT value FROM meta WHERE key='cash_flow_check:2026-06-18'",
            )[0][0]
        )
        self.assertEqual(marker["rows"], 2)
        self.assertEqual(marker["cum_net_flow"], 60.0)
        self.assertEqual(marker["base_date"], "2026-06-17")
        pre_base = json.loads(
            query(
                self.db,
                "SELECT value FROM meta WHERE key='cash_flow_check:2026-06-16'",
            )[0][0]
        )
        self.assertEqual(pre_base["rows"], 1)
        self.assertEqual(pre_base["cum_net_flow"], 0.0)

    def test_import_requires_migration(self):
        db = Path(self.tmp.name) / "unmigrated.db"
        fixtures.make_db(db, with_cash_flows=False)
        result = self.run_cli("import", "--csv", str(self.csv), "--db", str(db))
        self.assertEqual(result.returncode, 2)
        self.assertIn("数据层未升级", json.loads(result.stdout)["message"])


class AddCheckDeleteTest(CliTestBase):
    def setUp(self):
        super().setUp()
        self.make_old_db()
        self.migrate()

    def test_add_is_idempotent(self):
        args = [
            "add",
            "--trade-date",
            "2026-06-22",
            "--direction",
            "DEPOSIT",
            "--amount",
            "1000",
            "--note",
            "追加资金",
            "--db",
            str(self.db),
        ]
        first = self.run_cli(*args)
        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        payload = json.loads(first.stdout)
        self.assertEqual(payload["rows_added"], 1)
        marker = json.loads(
            query(
                self.db,
                "SELECT value FROM meta WHERE key='cash_flow_check:2026-06-22'",
            )[0][0]
        )
        self.assertEqual(marker["rows"], 1)
        self.assertEqual(marker["cum_net_flow"], 1000.0)

        second = self.run_cli(*args)
        self.assertEqual(second.returncode, 0, second.stderr or second.stdout)
        self.assertEqual(json.loads(second.stdout)["rows_added"], 0)
        self.assertEqual(query(self.db, "SELECT COUNT(*) FROM cash_flows")[0][0], 1)

    def test_check_command_confirms_zero_rows(self):
        result = self.run_cli("check", "--trade-date", "2026-06-22", "--db", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["check"]["rows"], 0)
        self.assertEqual(payload["check"]["cum_net_flow"], 0.0)

        with ReadOnlyStore(self.db) as store:
            check = store.cash_flow_check("2026-06-22")
        self.assertEqual(check["status"], "ok")
        self.assertEqual(check["verification"], "verified")
        self.assertEqual(check["current_rows"], 0)

    def test_delete_is_soft_and_invalidates_marker(self):
        db = fixtures.make_db(Path(self.tmp.name) / "withflows.db")
        result = self.run_cli(
            "delete",
            "--source-ref",
            "auto:wd-0619",
            "--db",
            str(db),
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        deleted_at = query(
            db,
            "SELECT deleted_at FROM cash_flows WHERE source_ref='auto:wd-0619'",
        )[0][0]
        self.assertTrue(deleted_at)

        with ReadOnlyStore(db) as store:
            check = store.cash_flow_check("2026-06-19")
        self.assertEqual(check["verification"], "mismatch")
        self.assertEqual(check["status"], "not_reported")


if __name__ == "__main__":
    unittest.main()
