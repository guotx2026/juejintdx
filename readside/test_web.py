# -*- coding: utf-8 -*-
"""只读 Web 接口自检：用 tests/fixtures.py 的合成状态库跑通全部端点。"""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from readside import event_rules, webapp  # noqa: E402
from readside.webapp import create_app, event_stream  # noqa: E402
from readside.webdata import now_text  # noqa: E402
from tests.fixtures import make_db  # noqa: E402

STRATEGY_STATUS = {
    "strategy_id": "S-001",
    "account_masked": "12****34",
    "mode": "live",
    "started_at": "2026-06-22 09:15:00",
    "version": "v0.1-ui-patch",
}


def _prepare(tmp_path, with_today_check: bool = True):
    db_path = make_db(tmp_path / "state.db")
    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE account ADD COLUMN nav_source TEXT")
    conn.execute("UPDATE account SET nav_source='counter'")
    conn.execute("ALTER TABLE positions ADD COLUMN prev_close_source TEXT")
    conn.execute("UPDATE positions SET prev_close_source='qfq' WHERE symbol='600000'")
    conn.executescript(
        """
        CREATE TABLE pools (
            pool_name TEXT PRIMARY KEY, max_symbols INTEGER, buy_amount REAL,
            take_profit REAL, stop_loss REAL, trail_trigger REAL,
            trail_drawdown REAL, blk_file TEXT, updated_at TEXT
        );
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT,
            pool TEXT, symbol TEXT, message TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO pools(pool_name, max_symbols, buy_amount, take_profit, stop_loss, "
        "trail_trigger, trail_drawdown, blk_file, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        [
            ("池A", 3, 10000.0, 0.08, 0.04, 0.0, 0.0, "A.blk", "2026-06-22 09:00:00"),
            ("池B", 1, 20000.0, 0.10, 0.05, 0.0, 0.0, "B.blk", "2026-06-22 09:00:00"),
        ],
    )
    conn.executemany(
        "INSERT INTO events(ts, level, pool, symbol, message) VALUES(?,?,?,?,?)",
        [
            ("2026-06-22 09:30:00", "INFO", "池A", "600000", "买入 600000 x100"),
            ("2026-06-22 10:00:00", "WARN", "池A", "600000", "行情延迟"),
            ("2026-06-22 10:05:00", "ERROR", "池B", "000002", "下单失败"),
        ],
    )
    meta = {
        "heartbeat": now_text(),
        "strategy_status": STRATEGY_STATUS,
        "last_snapshot": "2026-06-22 15:00:00",
        "snapshot_ok_at": "2026-06-22 15:00:00",
        "pool_sizes": {"池A": 3, "池B": 2},
    }
    if with_today_check:
        meta["cash_flow_check:" + now_text()[:10]] = {
            "rows": 0,
            "cum_net_flow": 20000.0,
            "checked_at": "2026-06-22 15:06:12",
        }
    conn.executemany(
        "INSERT OR REPLACE INTO meta(key, value, updated_at) VALUES(?,?,?)",
        [
            (key, json.dumps(value, ensure_ascii=False), "2026-06-22 15:06:12")
            for key, value in meta.items()
        ],
    )
    conn.commit()
    conn.close()
    return db_path


def _client(db_path):
    return TestClient(create_app(db_path, start_broadcaster=False))


def test_healthz_and_readyz(tmp_path):
    with _client(_prepare(tmp_path)) as client:
        assert client.get("/api/healthz").json() == {"ok": True}
        ready = client.get("/api/readyz").json()
        assert ready == {"db": "ok", "schema": "ok"}


def test_overview(tmp_path):
    with _client(_prepare(tmp_path)) as client:
        data = client.get("/api/overview").json()
        assert data["nav"] == 1221000.0
        assert data["available"] == 120000.0
        assert data["market_value"] == 1101000.0
        assert data["fpnl"] == 890.0
        assert data["position_count"] == 3
        assert data["nav_source"] == "counter"
        assert data["today_pnl"] == 0.0
        assert data["today_pnl_pct"] == 0.0
        assert data["today_pnl_verified"] is True
        assert data["data_ts"] == "2026-06-22 15:00:00"
        assert data["degraded"] == ""


def test_overview_pending_cash_flow_check(tmp_path):
    with _client(_prepare(tmp_path, with_today_check=False)) as client:
        data = client.get("/api/overview").json()
        assert data["today_pnl"] is None
        assert data["today_pnl_verified"] is False
        assert data["degraded"] == "cash_flow_check_pending"


def test_positions(tmp_path):
    with _client(_prepare(tmp_path)) as client:
        data = client.get("/api/positions").json()
        rows = {row["symbol"]: row for row in data["positions"]}
        assert set(rows) == {"600000", "000001", "000002"}
        assert rows["600000"]["prev_close"] == 10.0
        assert rows["600000"]["prev_close_source"] == "qfq"
        assert rows["600000"]["pnl_basis"] == "actual"
        assert rows["600000"]["today_pnl"] == 650.0
        assert rows["600000"]["today_pnl_pct"] is not None
        assert rows["600000"]["risk_status"] == "normal"
        assert rows["000001"]["today_pnl"] is None
        assert data["missing_prev_close_count"] == 1
        assert data["total"]["count"] == 3
        assert data["total"]["today_pnl"] == 700.0
        assert data["degraded"] == "missing_prev_close"


def test_equity(tmp_path):
    with _client(_prepare(tmp_path)) as client:
        data = client.get("/api/equity?days=90").json()
        assert len(data["points"]) == 3
        assert data["points"][0] == {
            "date": "2026-06-18",
            "adjusted_nav": 1000000.0,
            "net_flow": 50000.0,
            "cum_net_flow": 50000.0,
            "nav": 1050000.0,
        }
        assert data["points"][-1]["adjusted_nav"] == 1201000.0
        assert data["base_date"] == "2026-06-17"
        assert data["metrics"]["trading_days"] == 3
        assert data["metrics"]["range_return"] == pytest.approx(0.201)
        assert data["metrics"]["max_drawdown"] == pytest.approx(0.0)
        assert data["check_status"] == "not_reported"
        assert data["degraded"] == "cash_flow_check_pending"
        assert client.get("/api/equity?days=all").json()["metrics"]["trading_days"] == 3


def test_status_and_events(tmp_path):
    with _client(_prepare(tmp_path)) as client:
        status = client.get("/api/status").json()
        assert status["state"] == "running"
        assert status["state_text"] == "运行中"
        assert 0 <= status["heartbeat_age"] < 60
        assert status["strategy"]["strategy_id"] == "S-001"
        pools = {pool["pool_name"]: pool for pool in status["pools"]}
        assert pools["池A"]["held_count"] == 2
        assert pools["池A"]["symbol_count"] == 3
        assert pools["池B"]["held_count"] == 1
        assert pools["池B"]["full"] is True
        assert status["subscriptions"]["status"] == "not_reported"
        assert status["events_summary"]["total"] == 3
        assert status["events_summary"]["error"] == 1
        assert status["degraded"] == ""

        events = client.get("/api/events?limit=2").json()
        assert [event["level"] for event in events["events"]] == ["ERROR", "WARN"]
        assert [event["category"] for event in events["events"]] == ["trade", "system"]
        assert events["rules"]["version"] == event_rules.RULE_VERSION
        assert events["trades_status"] == "ok"
        assert [trade["side"] for trade in events["trades"]] == ["BUY", "BUY"]
        assert events["trades"][0]["symbol"] == "600000"
        assert events["latest_id"] == 3

        cursor = events["events"][-1]["id"]
        incremental = client.get("/api/events?since_id=%d" % cursor).json()
        assert [event["id"] for event in incremental["events"]] == [3]
        assert incremental["events"][0]["category"] == "trade"


def _stream_text(hub, last_event_id=None, stop="event: positions"):
    async def collect():
        chunks = []
        generator = event_stream(hub, last_event_id)
        try:
            async for chunk in generator:
                chunks.append(chunk)
                if stop in chunk:
                    break
        finally:
            await generator.aclose()
        return "".join(chunks)

    return asyncio.run(collect())


def test_stream_initial_snapshot(tmp_path):
    app = create_app(_prepare(tmp_path), start_broadcaster=False)
    text = _stream_text(app.state.hub)
    assert "retry: 3000" in text
    assert "event: overview" in text
    assert "event: positions" in text
    assert '"degraded": "missing_prev_close"' in text


def test_stream_last_event_id_replay(tmp_path):
    app = create_app(_prepare(tmp_path), start_broadcaster=False)
    hub = app.state.hub
    _stream_text(hub)
    assert [message["id"] for message in hub._ring] == [1, 2]

    replay = _stream_text(hub, "1")
    assert "event: positions" in replay
    assert "event: overview" not in replay

    # 缓冲能覆盖到 oldest-1 时仍回放；更旧则回落全量快照。
    full = _stream_text(hub, "0")
    assert "event: overview" in full
    assert "event: positions" in full


def test_stream_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "HEARTBEAT_INTERVAL_SECONDS", 0.01)
    app = create_app(_prepare(tmp_path), start_broadcaster=False)
    text = _stream_text(app.state.hub, stop="event: heartbeat")
    assert ": keep-alive" in text
    assert "event: heartbeat" in text


def test_positions_without_prev_close_column_degrades(tmp_path):
    db_path = make_db(tmp_path / "old.db", with_prev_close=False)
    with _client(db_path) as client:
        data = client.get("/api/positions").json()
        assert data["degraded"] == "schema_not_upgraded"
        assert data["total"]["today_pnl"] is None
        assert data["positions"]
        assert all(row["today_pnl"] is None for row in data["positions"])


def test_missing_database_degrades(tmp_path):
    with _client(tmp_path / "not-there.db") as client:
        assert client.get("/api/healthz").json() == {"ok": True}
        assert client.get("/api/readyz").json() == {
            "db": "unavailable",
            "schema": "not_upgraded",
        }
        assert client.get("/api/overview").json()["degraded"] == "db_unavailable"
        assert client.get("/api/positions").json()["degraded"] == "db_unavailable"
        assert client.get("/api/equity").json()["degraded"] == "db_unavailable"
        assert client.get("/api/status").json()["degraded"] == "db_unavailable"
        assert client.get("/api/events").json()["degraded"] == "db_unavailable"


def test_empty_schema_degrades(tmp_path):
    db_path = tmp_path / "empty.db"
    sqlite3.connect(str(db_path)).close()
    with _client(db_path) as client:
        assert client.get("/api/readyz").json() == {"db": "ok", "schema": "not_upgraded"}
        data = client.get("/api/overview").json()
        assert data["degraded"] == "schema_not_upgraded"
        assert data["nav"] is None
