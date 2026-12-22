"""Unit tests for TAIFEX-aligned K-bar filtering, resampling, upsert, and DB rebuild."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import download_futures_data as dfd


def _make_1k_bars(timestamps: list[str], base_price: float = 20000.0, code: str = "TXFR1") -> pd.DataFrame:
    rows = []
    for i, ts in enumerate(timestamps):
        p = base_price + i
        rows.append(
            {
                "code": code,
                "ts_datetime": pd.Timestamp(ts),
                "open": p,
                "high": p + 5.0,
                "low": p - 3.0,
                "close": p + 2.0,
                "volume": 10 + i,
            }
        )
    df = pd.DataFrame(rows).set_index("ts_datetime")
    return df


def _full_day_timestamps(date_str: str) -> list[str]:
    return [ts.strftime("%Y-%m-%d %H:%M:%S") for ts in pd.date_range(f"{date_str} 08:46:00", f"{date_str} 13:45:00", freq="1min")]


def _full_night_timestamps(start_date_str: str, next_date_str: str) -> list[str]:
    eve = [ts.strftime("%Y-%m-%d %H:%M:%S") for ts in pd.date_range(f"{start_date_str} 15:01:00", f"{start_date_str} 23:59:00", freq="1min")]
    morn = [ts.strftime("%Y-%m-%d %H:%M:%S") for ts in pd.date_range(f"{next_date_str} 00:00:00", f"{next_date_str} 05:00:00", freq="1min")]
    return eve + morn


def _to_fake_kbars(df_1k: pd.DataFrame) -> SimpleNamespace:
    return SimpleNamespace(
        ts=df_1k.index.astype("int64").tolist(),
        Open=df_1k["open"].tolist(),
        High=df_1k["high"].tolist(),
        Low=df_1k["low"].tolist(),
        Close=df_1k["close"].tolist(),
        Volume=df_1k["volume"].tolist(),
    )


def _setup_temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "test_kbar.db") -> str:
    db_path = str(tmp_path / name)
    monkeypatch.setenv("DB_NAME", db_path)
    dfd.reload_db_name()
    dfd.init_db()
    return db_path


def test_filter_valid_1k_bars_drops_out_of_session_and_invalid_ohlc():
    df = pd.DataFrame(
        [
            {"code": "TXFR1", "open": 100, "high": 105, "low": 99, "close": 102, "volume": 5},   # valid 05:00
            {"code": "TXFR1", "open": 100, "high": 100, "low": 100, "close": 100, "volume": 1},  # stray 05:01
            {"code": "TXFR1", "open": 100, "high": 105, "low": 99, "close": 102, "volume": 5},   # stray 08:45
            {"code": "TXFR1", "open": 100, "high": 105, "low": 99, "close": 102, "volume": 5},   # valid 08:46
            {"code": "TXFR1", "open": 0, "high": 105, "low": 0, "close": 102, "volume": 5},      # zero open
            {"code": "TXFR1", "open": 100, "high": 98, "low": 99, "close": 99, "volume": 5},     # high < low
            {"code": "TXFR1", "open": 100, "high": 105, "low": 99, "close": 102, "volume": -1},  # negative vol
            {"code": "TXFR1", "open": 100, "high": 105, "low": 99, "close": 102, "volume": 5},   # valid 13:45
            {"code": "TXFR1", "open": 100, "high": 100, "low": 100, "close": 100, "volume": 0},  # stray 13:46
            {"code": "TXFR1", "open": 100, "high": 100, "low": 100, "close": 100, "volume": 0},  # stray 15:00
            {"code": "TXFR1", "open": 100, "high": 105, "low": 99, "close": 102, "volume": 5},   # valid 15:01
        ],
        index=pd.DatetimeIndex(
            [
                "2026-12-18 05:00:00",
                "2026-12-18 05:01:00",
                "2026-12-18 08:45:00",
                "2026-12-18 08:46:00",
                "2026-12-18 09:00:00",
                "2026-12-18 09:01:00",
                "2026-12-18 09:02:00",
                "2026-12-18 13:45:00",
                "2026-12-18 13:46:00",
                "2026-12-18 15:00:00",
                "2026-12-18 15:01:00",
            ],
            name="ts_datetime",
        ),
    )

    clean = dfd.filter_valid_1k_bars(df)
    assert clean.index.strftime("%Y-%m-%d %H:%M:%S").tolist() == [
        "2026-12-18 05:00:00",
        "2026-12-18 08:46:00",
        "2026-12-18 13:45:00",
        "2026-12-18 15:01:00",
    ]


def test_5k_and_15k_closed_right_alignment_no_ghost_bars():
    ts_list = _full_night_timestamps("2026-12-17", "2026-12-18") + _full_day_timestamps("2026-12-18")
    df_1k = _make_1k_bars(ts_list)

    df_5k = dfd.aggregate_kbars(df_1k, "5min")
    day_5k = df_5k[(df_5k["ts"] >= "2026-12-18 08:45:00") & (df_5k["ts"] <= "2026-12-18 14:00:00")]
    assert len(day_5k) == 60
    assert day_5k["ts"].iloc[0] == "2026-12-18 08:50:00"
    assert day_5k["ts"].iloc[-1] == "2026-12-18 13:45:00"
    assert "2026-12-18 13:50:00" not in set(df_5k["ts"])
    assert "2026-12-18 05:05:00" not in set(df_5k["ts"])

    # Exact OHLCV check for 08:46..08:50 -> 08:50:00
    src_slice = df_1k.loc["2026-12-18 08:46:00":"2026-12-18 08:50:00"]
    bar_0850 = day_5k.iloc[0]
    assert bar_0850["open"] == src_slice["open"].iloc[0]
    assert bar_0850["high"] == src_slice["high"].max()
    assert bar_0850["low"] == src_slice["low"].min()
    assert bar_0850["close"] == src_slice["close"].iloc[-1]
    assert bar_0850["volume"] == src_slice["volume"].sum()

    df_15k = dfd.aggregate_kbars(df_1k, "15min")
    day_15k = df_15k[(df_15k["ts"] >= "2026-12-18 08:45:00") & (df_15k["ts"] <= "2026-12-18 14:15:00")]
    assert len(day_15k) == 20
    assert day_15k["ts"].iloc[0] == "2026-12-18 09:00:00"
    assert day_15k["ts"].iloc[-1] == "2026-12-18 13:45:00"
    assert "2026-12-18 14:00:00" not in set(df_15k["ts"])
    assert "2026-12-18 05:15:00" not in set(df_15k["ts"])


def test_30k_day_offset_and_night_alignment():
    ts_list = _full_night_timestamps("2026-12-17", "2026-12-18") + _full_day_timestamps("2026-12-18")
    df_1k = _make_1k_bars(ts_list)

    df_30k = dfd.aggregate_kbars(df_1k, "30min")
    day_30k = df_30k[(df_30k["ts"] >= "2026-12-18 08:45:00") & (df_30k["ts"] <= "2026-12-18 14:30:00")]
    night_30k = df_30k[df_30k["ts"] <= "2026-12-18 05:30:00"]

    assert day_30k["ts"].tolist() == [
        "2026-12-18 09:15:00",
        "2026-12-18 09:45:00",
        "2026-12-18 10:15:00",
        "2026-12-18 10:45:00",
        "2026-12-18 11:15:00",
        "2026-12-18 11:45:00",
        "2026-12-18 12:15:00",
        "2026-12-18 12:45:00",
        "2026-12-18 13:15:00",
        "2026-12-18 13:45:00",
    ]
    assert len(night_30k) == 28
    assert night_30k["ts"].iloc[0] == "2026-12-17 15:30:00"
    assert night_30k["ts"].iloc[-1] == "2026-12-18 05:00:00"


def test_60k_day_offset_and_night_alignment_no_ghost_bars():
    ts_list = _full_night_timestamps("2026-12-17", "2026-12-18") + _full_day_timestamps("2026-12-18")
    df_1k = _make_1k_bars(ts_list)

    df_60k = dfd.resample_60k(df_1k)
    day_60k = df_60k[(df_60k["ts"] >= "2026-12-18 08:45:00") & (df_60k["ts"] <= "2026-12-18 15:00:00")]
    night_60k = df_60k[df_60k["ts"] <= "2026-12-18 06:00:00"]

    assert day_60k["ts"].tolist() == [
        "2026-12-18 09:45:00",
        "2026-12-18 10:45:00",
        "2026-12-18 11:45:00",
        "2026-12-18 12:45:00",
        "2026-12-18 13:45:00",
    ]
    assert len(night_60k) == 14
    assert night_60k["ts"].iloc[0] == "2026-12-17 16:00:00"
    assert night_60k["ts"].iloc[-1] == "2026-12-18 05:00:00"
    assert "2026-12-18 14:45:00" not in set(df_60k["ts"])
    assert "2026-12-18 06:00:00" not in set(df_60k["ts"])


def test_1d_taifex_trading_day_weekend_holiday_and_trailing_night():
    ts_list = (
        _full_night_timestamps("2026-02-25", "2026-02-26")
        + _full_day_timestamps("2026-02-26")
        # 228 holiday + weekend: Thu night -> Mon day
        + _full_night_timestamps("2026-02-26", "2026-02-27")
        + _full_day_timestamps("2026-03-02")
        # Trailing night session without next day session yet
        + _full_night_timestamps("2026-03-02", "2026-03-03")
    )
    df_1k = _make_1k_bars(ts_list)
    df_1d = dfd.resample_1d(df_1k)

    assert df_1d["ts"].tolist() == [
        "2026-02-26 00:00:00",
        "2026-03-02 00:00:00",
    ]
    # Check 2026-03-02 includes Thu 02-26 15:01 through Mon 03-02 13:45
    src_0302 = df_1k.loc["2026-02-26 15:01:00":"2026-03-02 13:45:00"]
    row_0302 = df_1d.iloc[1]
    assert row_0302["open"] == src_0302["open"].iloc[0]
    assert row_0302["high"] == src_0302["high"].max()
    assert row_0302["low"] == src_0302["low"].min()
    assert row_0302["close"] == src_0302["close"].iloc[-1]
    assert row_0302["volume"] == src_0302["volume"].sum()

    # Partial intraday day session (up to 10:00) IS emitted
    partial_ts = _full_night_timestamps("2026-03-02", "2026-03-03") + [
        t.strftime("%Y-%m-%d %H:%M:%S") for t in pd.date_range("2026-03-03 08:46:00", "2026-03-03 10:00:00", freq="1min")
    ]
    df_partial_1d = dfd.resample_1d(_make_1k_bars(partial_ts))
    assert df_partial_1d["ts"].tolist() == ["2026-03-03 00:00:00"]


def test_download_kbars_upsert_overwrites_partial_intraday_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = _setup_temp_db(tmp_path, monkeypatch)
    contract = SimpleNamespace(code="TXFR1")

    full_ts = _full_night_timestamps("2026-12-17", "2026-12-18") + _full_day_timestamps("2026-12-18")
    df_all = _make_1k_bars(full_ts)

    # First run at 09:46 (only 1 minute of 10:45 60K bar exists)
    df_early = df_all.loc[:"2026-12-18 09:46:00"]
    api_early = SimpleNamespace(kbars=lambda contract, start, end: _to_fake_kbars(df_early))
    dfd.download_kbars(api_early, contract, "2026-12-17", "2026-12-18")

    # Second run at 13:45 (full day closed)
    api_full = SimpleNamespace(kbars=lambda contract, start, end: _to_fake_kbars(df_all))
    dfd.download_kbars(api_full, contract, "2026-12-17", "2026-12-18")

    conn = sqlite3.connect(db_path)
    try:
        row_60k = conn.execute(
            "SELECT open, high, low, close, volume FROM futures60k WHERE code='TXFR1' AND ts='2026-12-18 10:45:00'"
        ).fetchone()
        expected_60k_vol = int(df_all.loc["2026-12-18 09:46:00":"2026-12-18 10:45:00"]["volume"].sum())
        assert row_60k is not None
        assert row_60k[4] == expected_60k_vol

        row_1d = conn.execute(
            "SELECT open, high, low, close, volume FROM futures1d WHERE code='TXFR1' AND ts='2026-12-18 00:00:00'"
        ).fetchone()
        assert row_1d is not None
        assert row_1d[4] == int(df_all["volume"].sum())
        assert row_1d[3] == float(df_all["close"].iloc[-1])
    finally:
        conn.close()


def test_main_py_duplicate_ts_datetime_column_compatibility():
    ts_list = _full_night_timestamps("2026-12-17", "2026-12-18") + _full_day_timestamps("2026-12-18")
    df_1k = _make_1k_bars(ts_list).copy()
    # Mirror app/main.py: both index and column named 'ts_datetime'
    df_1k["ts_datetime"] = df_1k.index

    for df_out in (
        dfd.aggregate_kbars(df_1k, "5min"),
        dfd.aggregate_kbars(df_1k, "15min"),
        dfd.resample_30k(df_1k),
        dfd.resample_60k(df_1k),
        dfd.resample_1d(df_1k),
    ):
        assert not df_out.empty
        assert list(df_out.columns) == dfd.STANDARD_KBAR_COLS


def test_rebuild_higher_timeframes_cleans_ghost_bars_and_invalid_1k(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = _setup_temp_db(tmp_path, monkeypatch)
    ts_list = _full_night_timestamps("2026-12-17", "2026-12-18") + _full_day_timestamps("2026-12-18")
    df_valid = _make_1k_bars(ts_list)
    dfd.save_to_db(dfd._format_resampled_output(df_valid, "TXFR1"), "futures1k", upsert=True)

    # Inject stray out-of-session 1K row and legacy ghost HTF rows
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO futures1k VALUES ('TXFR1', '2026-12-18 13:46:00', 100, 100, 100, 100, 0)")
        conn.execute("INSERT INTO futures5k VALUES ('TXFR1', '2026-12-18 13:50:00', 100, 100, 100, 100, 1)")
        conn.execute("INSERT INTO futures60k VALUES ('TXFR1', '2026-12-18 14:45:00', 100, 100, 100, 100, 1)")
        conn.execute("INSERT INTO futures1d VALUES ('TXFR1', '2026-12-19 00:00:00', 100, 100, 100, 100, 1)")
        conn.commit()
    finally:
        conn.close()

    summary = dfd.rebuild_higher_timeframes(clean_1k=True, create_backup=True)
    assert summary["backup_path"] is not None
    assert Path(summary["backup_path"]).exists()
    assert summary["removed_1k"]["TXFR1"] == 1

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM futures1k WHERE ts='2026-12-18 13:46:00'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM futures5k WHERE ts='2026-12-18 13:50:00'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM futures60k WHERE ts='2026-12-18 14:45:00'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM futures1d WHERE ts='2026-12-19 00:00:00'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM futures1d WHERE ts='2026-12-18 00:00:00'").fetchone()[0] == 1
    finally:
        conn.close()


def test_filter_valid_1k_bars_rejects_weekend_rehearsal_keeps_saturday_night():
    timestamps = [
        "2025-11-22 04:59:00",  # Saturday early morning (valid Fri night session)
        "2025-11-22 11:31:00",  # Saturday TAIFEX rehearsal test (invalid)
        "2025-11-23 10:00:00",  # Sunday (invalid)
        "2025-11-24 02:00:00",  # Monday early morning (invalid, no Sunday night session)
        "2025-11-24 08:46:00",  # Monday day open (valid)
    ]
    df = _make_1k_bars(timestamps)
    clean = dfd.filter_valid_1k_bars(df)
    assert clean.index.strftime("%Y-%m-%d %H:%M:%S").tolist() == [
        "2025-11-22 04:59:00",
        "2025-11-24 08:46:00",
    ]


def test_refetch_1k_range_chunks_upserts_and_rebuilds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = _setup_temp_db(tmp_path, monkeypatch)

    # Seed DB with a frozen partial 1K bar (vol=19) and a Saturday rehearsal bar
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO futures1k VALUES ('TXFR1', '2026-12-18 10:38:00', 38700, 38710, 38690, 38705, 19)")
        conn.execute("INSERT INTO futures1k VALUES ('TXFR1', '2025-11-22 11:31:00', 26480, 26480, 26475, 26475, 5)")
        conn.commit()
    finally:
        conn.close()

    df_full = _make_1k_bars(["2026-12-18 10:38:00", "2026-12-18 10:39:00"], base_price=38700.0)
    df_full.loc[pd.Timestamp("2026-12-18 10:38:00"), "volume"] = 563
    df_full.loc[pd.Timestamp("2026-12-18 10:39:00"), "volume"] = 200

    calls = []

    def fake_kbars(contract, start, end):
        calls.append((start, end))
        s_dt = pd.Timestamp(start)
        e_dt = pd.Timestamp(end) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
        sub = df_full.loc[s_dt:e_dt]
        if sub.empty:
            return SimpleNamespace(ts=[], Open=[], High=[], Low=[], Close=[], Volume=[])
        return _to_fake_kbars(sub)

    fake_contract = SimpleNamespace(code="TXFR1")
    fake_api = SimpleNamespace(
        Contracts=SimpleNamespace(Futures=SimpleNamespace(TXF=SimpleNamespace(TXFR1=fake_contract))),
        kbars=fake_kbars,
    )

    summary = dfd.refetch_1k_range(
        "2026-11-10",
        "2026-12-24",
        code="TXFR1",
        chunk_days=30,
        rebuild=True,
        create_backup=True,
        api=fake_api,
    )
    assert len(calls) == 2
    assert summary["backup_path"] is not None
    assert Path(summary["backup_path"]).exists()
    assert summary["upserted_1k"] == 2
    assert summary["rebuild_summary"]["removed_1k"]["TXFR1"] == 1

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT volume FROM futures1k WHERE ts='2026-12-18 10:38:00'").fetchone()[0] == 563
        assert conn.execute("SELECT COUNT(*) FROM futures1k WHERE ts='2025-11-22 11:31:00'").fetchone()[0] == 0
        assert conn.execute("SELECT volume FROM futures60k WHERE ts='2026-12-18 10:45:00'").fetchone()[0] == 763
    finally:
        conn.close()
