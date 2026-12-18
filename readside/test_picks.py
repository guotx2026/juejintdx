# -*- coding: utf-8 -*-
"""自动选股只读接口：有数据、空数据、缺表、关注池为 0、名称缺失。"""

from __future__ import annotations

import json
import sqlite3

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

import auto_picks  # noqa: E402
from readside.webapp import create_app  # noqa: E402
from tests.fixtures import make_db  # noqa: E402

PICKS = [
    ("20260622", "600000", "SHSE.600000", 10.5, "focus", 3),
    ("20260622", "000001", "SZSE.000001", 9.2, "shrink", 2),
    ("20260622", "000002", None, 11.0, "pullback", 1),
    ("20260622", "600519", "SHSE.600519", 1700.0, "candidate", 0),
    ("20260618", "600036", "SHSE.600036", 34.0, "focus", 3),
    ("20260619", "601318", "SHSE.601318", 48.0, "shrink", 2),
]

FUNNEL_DAYS = [
    ("20260618", 10, 6, 3, 0),
    ("20260619", 11, 7, 4, 0),
    ("20260620", 12, 8, 4, 0),
    ("20260621", 9, 5, 3, 0),
    ("20260622", 13, 9, 5, 0),
]


def _add_pick_tables(db_path, *, seed: bool = True):
    conn = sqlite3.connect(db_path)
    conn.executescript(auto_picks.SCHEMA)
    if seed:
        conn.executemany(
            "INSERT INTO stock_picks(pick_date, code, symbol, entry_price, batch, level, "
            "level_rank, source, imported_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    date,
                    code,
                    symbol,
                    price,
                    "funnel",
                    level,
                    rank,
                    "blocknew_blk",
                    date[:4] + "-" + date[4:6] + "-" + date[6:] + " 15:05:00",
                    date[:4] + "-" + date[4:6] + "-" + date[6:] + " 15:05:00",
                )
                for date, code, symbol, price, level, rank in PICKS
            ],
        )
        for index, row in enumerate(PICKS, start=1):
            for horizon in auto_picks.DEFAULT_HORIZONS:
                conn.execute(
                    "INSERT INTO stock_pick_returns(pick_id, horizon, entry_price, exit_price, "
                    "return_pct, max_gain_pct, max_drawdown_pct, peak_drawdown_pct, bars, "
                    "computed_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        index,
                        horizon,
                        row[3],
                        row[3] * 1.01,
                        1.0 + horizon * 0.2,
                        2.0 + horizon * 0.1,
                        -0.5 - horizon * 0.1,
                        -0.8 - horizon * 0.1,
                        horizon,
                        "2026-06-23 16:00:00",
                    ),
                )
        conn.executemany(
            "INSERT INTO funnel_snapshots(snapshot_date, candidate, pullback, shrink, focus, "
            "imported_at) VALUES(?,?,?,?,?,?)",
            [
                (date, candidate, pullback, shrink, focus, date[:4] + "-" + date[4:6] + "-" + date[6:] + " 15:10:00")
                for date, candidate, pullback, shrink, focus in FUNNEL_DAYS
            ],
        )
        conn.executemany(
            "INSERT INTO board_snapshots(snapshot_date, board_code, board_name, source) "
            "VALUES(?,?,?,?)",
            [
                ("20260622", "881007", "半导体", "RMBK"),
                ("20260622", "881008", "人工智能", "RMBK"),
            ],
        )
        conn.executemany(
            "INSERT INTO pick_params(snapshot_date, key, value, source) VALUES(?,?,?,?)",
            [
                ("20260622", "win", 5.0, "param"),
                ("20260622", "vol_avg", 0.85, "param"),
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value, updated_at) VALUES(?,?,?)",
            (
                "security_names",
                json.dumps(
                    {
                        "names": {
                            "SHSE.600000": "浦发银行",
                            "SZSE.000001": "平安银行",
                        },
                        "date": "2026-06-22",
                        "updated_at": "2026-06-22 09:15:00",
                        "missing": 0,
                    },
                    ensure_ascii=False,
                ),
                "2026-06-22 09:15:00",
            ),
        )
    conn.commit()
    conn.close()
    return db_path


def _client(db_path):
    return TestClient(create_app(db_path, start_broadcaster=False))


def test_picks_with_names_prices_and_level_filter(tmp_path):
    db_path = _add_pick_tables(make_db(tmp_path / "state.db"))
    with _client(db_path) as client:
        data = client.get("/api/picks?date=2026-06-22&batch=funnel").json()
        assert data["status"] == "ok"
        assert data["count"] == 4
        assert data["date"] == "2026-06-22"
        assert data["levels"] == {"candidate": 1, "pullback": 1, "shrink": 1, "focus": 1}
        rows = {row["code"]: row for row in data["picks"]}
        assert rows["600000"]["name_display"] == "浦发银行"
        assert rows["600000"]["level"] == "focus"
        assert rows["600000"]["entry_price"] == 10.5
        assert rows["600000"]["price"] == 11.0
        assert rows["600000"]["change_pct"] == pytest.approx(0.047619)
        assert rows["000002"]["name_display"] == "000002（未同步）"
        assert rows["600519"]["price"] is None

        focus = client.get("/api/picks?date=2026-06-22&batch=funnel&level=focus").json()
        assert [row["code"] for row in focus["picks"]] == ["600000"]
        candidate = client.get("/api/picks?date=2026-06-22&batch=funnel&level=candidate").json()
        assert candidate["count"] == 4

        latest = client.get("/api/picks?batch=funnel").json()
        assert latest["date"] == "2026-06-22"
        assert latest["count"] == 4


def test_picks_empty_day_returns_empty_not_error(tmp_path):
    db_path = _add_pick_tables(make_db(tmp_path / "state.db"))
    with _client(db_path) as client:
        data = client.get("/api/picks?date=2026-06-20&batch=funnel").json()
        assert data["status"] == "empty"
        assert data["count"] == 0
        assert data["picks"] == []
        assert data["latest_date"] == "2026-06-22"
        assert data["degraded"] == ""


def test_missing_pick_tables_degrade_to_not_upgraded(tmp_path):
    db_path = make_db(tmp_path / "state.db")
    with _client(db_path) as client:
        picks = client.get("/api/picks").json()
        assert picks["status"] == "not_upgraded"
        assert picks["degraded"] == "schema_not_upgraded"
        assert picks["picks"] == []

        funnel = client.get("/api/funnel").json()
        assert funnel["status"] == "not_upgraded"
        assert funnel["degraded"] == "schema_not_upgraded"

        stats = client.get("/api/pick-stats").json()
        assert stats["status"] == "not_upgraded"
        assert stats["degraded"] == "schema_not_upgraded"


def test_missing_columns_degrade_to_not_upgraded(tmp_path):
    db_path = make_db(tmp_path / "state.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE stock_picks (
            id INTEGER PRIMARY KEY, pick_date TEXT, code TEXT, batch TEXT,
            level TEXT, entry_price REAL
        );
        CREATE TABLE funnel_snapshots (
            snapshot_date TEXT PRIMARY KEY, candidate INTEGER,
            pullback INTEGER, shrink INTEGER
        );
        """
    )
    conn.commit()
    conn.close()
    with _client(db_path) as client:
        picks = client.get("/api/picks").json()
        assert picks["status"] == "not_upgraded"
        assert "level_rank" in picks["message"]
        funnel = client.get("/api/funnel").json()
        assert funnel["status"] == "not_upgraded"
        assert "focus" in funnel["message"]
        stats = client.get("/api/pick-stats").json()
        assert stats["status"] == "not_upgraded"


def test_empty_pick_tables_are_insufficient_data(tmp_path):
    db_path = _add_pick_tables(make_db(tmp_path / "state.db"), seed=False)
    with _client(db_path) as client:
        assert client.get("/api/picks").json()["status"] == "empty"
        funnel = client.get("/api/funnel").json()
        assert funnel["status"] == "insufficient_data"
        assert funnel["daily"] == []
        stats = client.get("/api/pick-stats").json()
        assert stats["status"] == "insufficient_data"
        assert stats["groups"] == []


def test_funnel_zero_focus_boards_and_params(tmp_path):
    db_path = _add_pick_tables(make_db(tmp_path / "state.db"))
    with _client(db_path) as client:
        data = client.get("/api/funnel?days=30").json()
        assert data["status"] == "ok"
        assert data["window_end"] == "2026-06-22"
        assert len(data["daily"]) == 5
        assert data["latest"]["date"] == "2026-06-22"
        assert data["latest"]["focus"] == 0
        assert data["latest"]["conversion"]["shrink_to_focus_pct"] == 0.0
        assert data["daily"][-1]["focus"] == 0
        assert data["counts"]["focus"] == 0
        assert data["conversion_status"] == "ok"
        assert data["conversion"]["candidate_to_pullback_pct"] == pytest.approx(63.6)
        assert [board["code"] for board in data["boards"]] == ["881007", "881008"]
        assert data["boards_status"] == "ok"
        assert data["params"]["win"] == 5.0
        assert data["params_status"] == "ok"


def test_funnel_without_board_or_param_tables_still_returns_counts(tmp_path):
    db_path = make_db(tmp_path / "state.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(
        "CREATE TABLE funnel_snapshots (snapshot_date TEXT PRIMARY KEY, candidate INTEGER, "
        "pullback INTEGER, shrink INTEGER, focus INTEGER, imported_at TEXT);"
    )
    conn.execute(
        "INSERT INTO funnel_snapshots VALUES('20260622', 10, 6, 3, 0, '2026-06-22 15:10:00')"
    )
    conn.commit()
    conn.close()
    with _client(db_path) as client:
        data = client.get("/api/funnel").json()
        assert data["status"] == "ok"
        assert data["counts"]["candidate"] == 10
        assert data["boards"] == []
        assert data["boards_status"] == "not_upgraded"
        assert data["params"] == {}
        assert data["params_status"] == "not_upgraded"
        assert data["degraded"] == ""


def test_pick_stats_level_and_month_groups(tmp_path):
    db_path = _add_pick_tables(make_db(tmp_path / "state.db"))
    with _client(db_path) as client:
        level = client.get(
            "/api/pick-stats?batch=funnel&group_by=level&from=2026-06-01&to=2026-06-30"
        ).json()
        assert level["status"] == "ok"
        assert level["horizons"]["1"]["status"] == "ok"
        assert level["horizons"]["1"]["n"] == 6
        assert level["horizons"]["1"]["win_rate_pct"] == 100.0
        assert level["horizons"]["1"]["hit_rate_pct"] == 100.0
        assert level["horizons"]["10"]["n"] == 6
        assert [group["key"] for group in level["groups"]] == [
            "candidate",
            "pullback",
            "shrink",
            "focus",
        ]
        assert level["groups"][0]["n_picks"] == 1
        assert level["groups"][0]["horizons"]["1"]["status"] == "insufficient_data"
        assert level["catalog"]["total_picks"] == 6

        month = client.get("/api/pick-stats?batch=funnel&group_by=month").json()
        assert month["groups"][0]["key"] == "2026-06"
        assert month["groups"][0]["n_picks"] == 6
        assert month["groups"][0]["horizons"]["1"]["status"] == "ok"


def test_pick_stats_insufficient_samples(tmp_path):
    db_path = _add_pick_tables(make_db(tmp_path / "state.db"), seed=False)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO stock_picks(pick_date, code, symbol, entry_price, batch, level, "
        "level_rank, source) VALUES('20260622','600000','SHSE.600000',10.5,'funnel','focus',3,'ebk')"
    )
    for horizon in auto_picks.DEFAULT_HORIZONS:
        conn.execute(
            "INSERT INTO stock_pick_returns(pick_id, horizon, return_pct, max_gain_pct, "
            "max_drawdown_pct, peak_drawdown_pct) VALUES(1,?,?,?,?,?)",
            (horizon, 1.0, 2.0, -0.5, -0.8),
        )
    conn.commit()
    conn.close()
    with _client(db_path) as client:
        data = client.get("/api/pick-stats?batch=funnel&group_by=level").json()
        assert data["status"] == "insufficient_data"
        assert data["horizons"]["1"]["status"] == "insufficient_data"
        assert data["horizons"]["1"]["n"] == 1
        assert data["groups"][0]["horizons"]["1"]["status"] == "insufficient_data"
        assert "样本" in data["reason"]


def test_missing_database_degrades_for_pick_endpoints(tmp_path):
    with _client(tmp_path / "not-there.db") as client:
        assert client.get("/api/picks").json()["degraded"] == "db_unavailable"
        assert client.get("/api/funnel").json()["degraded"] == "db_unavailable"
        assert client.get("/api/pick-stats").json()["degraded"] == "db_unavailable"
