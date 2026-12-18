# -*- coding: utf-8 -*-
"""
Unit & API tests for the Historical Futures Data Explorer (`/history`).
"""

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import history_service
from app.main import app


def _create_synthetic_db(db_path: Path) -> sqlite3.Connection:
    """Create a temporary SQLite database populated with synthetic futures K-bars."""
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    cur = conn.cursor()

    tables = ["futures1k", "futures5k", "futures15k", "futures30k", "futures60k", "futures1d"]
    for tbl in tables:
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {tbl} (
                code TEXT,
                ts TIMESTAMP,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume INTEGER,
                PRIMARY KEY (code, ts)
            )
            """
        )

    # 1. Populate futures5k: 2026-12-16 day + night (crossing midnight into 2026-12-17) + 2026-12-17 day
    rows_5k = []
    # Day 2026-12-16: 08:50 .. 13:45 (60 bars) with swing + BOS + FVG + OB pattern
    base_dt = datetime(2026, 12, 16, 8, 50, 0)
    price = 23000.0
    for i in range(60):
        ts_dt = base_dt + timedelta(minutes=5 * i)
        # Create a small pullback then strong bullish breakout around i=20..23
        if i == 19:
            o, h, l, c, v = price, price + 4, price - 12, price - 10, 200
        elif i == 20:
            o, h, l, c, v = price - 10, price + 5, price - 12, price + 2, 250
        elif i == 21:
            # Strong BOS bar leaving Bullish FVG between i=19 high (price+4) and i=21 low (price+14)
            o, h, l, c, v = price + 2, price + 42, price + 14, price + 40, 800
        else:
            delta = 3.0 if (i % 3 != 0) else -2.0
            o = price
            c = price + delta
            h = max(o, c) + 4.0
            l = min(o, c) - 4.0
            v = 120 + (i % 5) * 10
        price = c
        rows_5k.append(("TXFR1", ts_dt.strftime("%Y-%m-%d %H:%M:%S"), o, h, l, c, v))

    # Night 2026-12-16: 15:05 .. 23:55 and 2026-12-17 00:00 .. 04:55 (60 bars)
    night_dt = datetime(2026, 12, 16, 15, 5, 0)
    for i in range(30):
        ts_dt = night_dt + timedelta(minutes=5 * i)
        o = price
        c = price + (2.0 if i % 2 == 0 else -1.0)
        rows_5k.append(("TXFR1", ts_dt.strftime("%Y-%m-%d %H:%M:%S"), o, max(o, c) + 3, min(o, c) - 3, c, 90))
        price = c

    after_midnight_dt = datetime(2026, 12, 17, 0, 5, 0)
    for i in range(15):
        ts_dt = after_midnight_dt + timedelta(minutes=5 * i)
        o = price
        c = price + 1.5
        rows_5k.append(("TXFR1", ts_dt.strftime("%Y-%m-%d %H:%M:%S"), o, c + 2, o - 2, c, 70))
        price = c

    # Day 2026-12-17: 08:50 .. 10:00 (15 bars)
    day2_dt = datetime(2026, 12, 17, 8, 50, 0)
    for i in range(15):
        ts_dt = day2_dt + timedelta(minutes=5 * i)
        o = price
        c = price + 2.5
        rows_5k.append(("TXFR1", ts_dt.strftime("%Y-%m-%d %H:%M:%S"), o, c + 3, o - 2, c, 150))
        price = c

    cur.executemany(
        "INSERT INTO futures5k (code, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows_5k,
    )

    # 2. Populate futures60k (specifically including 14:45:00 day close bar & 00:00/01:00 night bars)
    rows_60k = [
        ("TXFR1", "2026-12-17 09:45:00", 23100, 23150, 23080, 23140, 1200),
        ("TXFR1", "2026-12-17 14:45:00", 23140, 23180, 23120, 23170, 900),
        ("TXFR1", "2026-12-17 16:00:00", 23170, 23200, 23160, 23190, 500),
        ("TXFR1", "2026-12-17 01:00:00", 23050, 23090, 23040, 23080, 400),
    ]
    cur.executemany(
        "INSERT INTO futures60k (code, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows_60k,
    )

    # 3. Populate futures1d
    rows_1d = [
        ("TXFR1", "2026-12-16 00:00:00", 23000, 23120, 22980, 23100, 50000),
        ("TXFR1", "2026-12-17 00:00:00", 23100, 23200, 23040, 23190, 48000),
    ]
    cur.executemany(
        "INSERT INTO futures1d (code, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows_1d,
    )

    # 4. Populate futures1k (minimal rows)
    rows_1k = [
        ("TXFR1", "2026-12-17 08:46:00", 23100, 23110, 23095, 23105, 50),
        ("TXFR1", "2026-12-17 08:47:00", 23105, 23115, 23104, 23112, 60),
        ("TXFR1", "2026-12-17 09:00:00", 23112, 23125, 23110, 23120, 80),
        ("TXFR1", "2026-12-17 15:01:00", 23120, 23130, 23118, 23128, 30),
    ]
    cur.executemany(
        "INSERT INTO futures1k (code, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows_1k,
    )

    conn.commit()
    return conn


@pytest.fixture()
def synthetic_conn(tmp_path):
    db_file = tmp_path / "test_futures.db"
    conn = _create_synthetic_db(db_file)
    try:
        yield conn
    finally:
        conn.close()


def test_metadata_returns_contracts_and_bounds(synthetic_conn):
    meta = history_service.get_history_metadata(synthetic_conn)
    assert meta["codes"] == ["TXFR1"]
    assert meta["default_code"] == "TXFR1"
    assert meta["timeframes"]["5k"]["TXFR1"]["count"] == 120
    assert meta["timeframes"]["5k"]["TXFR1"]["min_date"] == "2026-12-16"
    assert meta["timeframes"]["5k"]["TXFR1"]["max_date"] == "2026-12-17"
    assert meta["timeframes"]["60k"]["TXFR1"]["count"] == 4
    assert meta["timeframes"]["1d"]["TXFR1"]["count"] == 2


def test_validation_errors(synthetic_conn):
    with pytest.raises(ValueError, match="Unsupported timeframe"):
        history_service.query_history_kbars(synthetic_conn, timeframe="99k")

    with pytest.raises(ValueError, match="Unsupported session"):
        history_service.query_history_kbars(synthetic_conn, session="invalid")

    with pytest.raises(ValueError, match="orb_minutes"):
        history_service.query_history_kbars(synthetic_conn, orb_minutes=45)

    with pytest.raises(ValueError, match="start_date"):
        history_service.query_history_kbars(
            synthetic_conn, start_date="2026-12-17", end_date="2026-12-16"
        )


def test_session_filtering_including_60k_1445_and_midnight(synthetic_conn):
    day_res = history_service.query_history_kbars(
        synthetic_conn,
        code="TXFR1",
        timeframe="60k",
        start_date="2026-12-17",
        end_date="2026-12-17",
        session="day",
    )
    day_times = [b["ts"] for b in day_res["kbars"]]
    assert day_times == ["2026-12-17 09:45:00", "2026-12-17 14:45:00"]
    assert all(b["session"] == "日盤" for b in day_res["kbars"])

    night_res = history_service.query_history_kbars(
        synthetic_conn,
        code="TXFR1",
        timeframe="60k",
        start_date="2026-12-17",
        end_date="2026-12-17",
        session="night",
    )
    night_times = [b["ts"] for b in night_res["kbars"]]
    assert night_times == ["2026-12-17 01:00:00", "2026-12-17 16:00:00"]
    assert all(b["session"] == "夜盤" for b in night_res["kbars"])

    # 1D ignores day/night session filter
    daily_res = history_service.query_history_kbars(
        synthetic_conn,
        code="TXFR1",
        timeframe="1d",
        start_date="2026-12-16",
        end_date="2026-12-17",
        session="night",
    )
    assert daily_res["summary"]["returned_count"] == 2
    assert daily_res["query"]["session"] == "all"
    assert all(b["session"] == "日線" for b in daily_res["kbars"])


def test_truncation_returns_latest_ascending_rows(synthetic_conn):
    res = history_service.query_history_kbars(
        synthetic_conn,
        code="TXFR1",
        timeframe="5k",
        start_date="2026-12-16",
        end_date="2026-12-17",
        limit=50,
    )
    assert res["summary"]["total_count"] == 120
    assert res["summary"]["returned_count"] == 50
    assert res["summary"]["truncated"] is True
    # Must be ascending order and end at the latest 5k bar
    ts_list = [b["ts"] for b in res["kbars"]]
    assert ts_list == sorted(ts_list)
    assert ts_list[-1] == "2026-12-17 10:00:00"


def test_indicators_ma_vwap_fvg_ob_orb(synthetic_conn):
    res = history_service.query_history_kbars(
        synthetic_conn,
        code="TXFR1",
        timeframe="5k",
        start_date="2026-12-16",
        end_date="2026-12-17",
        include_ma=True,
        include_vwap=True,
        include_fvg=True,
        include_ob=True,
        include_orb=True,
        orb_minutes=15,
    )
    ind = res["indicators"]
    assert len(ind["ma"]["ma5"]) > 100
    assert len(ind["ma"]["ma20"]) > 90
    assert len(ind["ma"]["ma60"]) >= 60
    assert len(ind["vwap"]) == 120
    # Bullish FVG created at i=21 should be detected
    assert any(f["direction"] == "BULLISH" and f["gap"] >= 2.0 for f in ind["fvg"])
    # ORB should have day 2026-12-16, night 2026-12-16, and day 2026-12-17
    assert len(ind["orb"]) == 3

    # Warm-up MA verification: querying only 2026-12-17 (15 bars) should still yield MA5/MA20/MA60 from prior bars
    res_day2 = history_service.query_history_kbars(
        synthetic_conn,
        code="TXFR1",
        timeframe="5k",
        start_date="2026-12-17",
        end_date="2026-12-17",
        session="day",
        include_ma=True,
    )
    assert len(res_day2["indicators"]["ma"]["ma60"]) == 15

    # ORB omitted on 60k
    res_60k = history_service.query_history_kbars(
        synthetic_conn,
        code="TXFR1",
        timeframe="60k",
        start_date="2026-12-17",
        end_date="2026-12-17",
        include_orb=True,
    )
    assert res_60k["indicators"]["orb"] == []


def test_fastapi_history_routes(monkeypatch, tmp_path):
    db_file = tmp_path / "api_test.db"
    conn = _create_synthetic_db(db_file)
    conn.close()

    monkeypatch.setattr(
        "app.main.get_db_connection",
        lambda: sqlite3.connect(str(db_file), timeout=30.0),
    )

    # IMPORTANT: Do not use `with TestClient(app):` so Shioaji lifespan is not invoked.
    client = TestClient(app)

    page_resp = client.get("/history")
    assert page_resp.status_code == 200
    assert "歷史資料查詢與結構分析" in page_resp.text

    meta_resp = client.get("/api/history/meta")
    assert meta_resp.status_code == 200
    meta_json = meta_resp.json()
    assert meta_json["success"] is True
    assert "TXFR1" in meta_json["codes"]

    kbars_resp = client.get(
        "/api/history/kbars",
        params={
            "code": "TXFR1",
            "timeframe": "5k",
            "include_ma": "true",
            "include_vwap": "true",
            "include_fvg": "true",
            "include_ob": "true",
            "include_orb": "true",
        },
    )
    assert kbars_resp.status_code == 200
    kjson = kbars_resp.json()
    assert kjson["success"] is True
    assert kjson["summary"]["returned_count"] > 0
    assert "ma" in kjson["indicators"]

    bad_resp = client.get("/api/history/kbars", params={"timeframe": "2h"})
    assert bad_resp.status_code == 400
