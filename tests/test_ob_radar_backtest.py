"""Tests for OB Radar 3-Model Futures Backtest Engine & Routes."""

import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.strategy.ob_radar_backtest import (
    OBRadarBacktester,
    OBRadarConfig,
    compute_atr,
    detect_galen_pa_arrays,
    load_futures_multi_tf,
    run_ob_radar_backtest,
    run_ob_radar_compare,
)


def _build_synthetic_multi_tf() -> dict[str, pd.DataFrame]:
    """
    構造具備明確上漲/回踩/反彈結構的多時區期貨資料：
    - 1D: 穩定上升趨勢 (Close > MA20 > MA60)，最後一日維持多頭
    - 60K / 15K / 5K: 包含多段拉回後強烈上攻的 Bullish OB + FVG，
      以及回踩 OB 後收出 Pinbar / TBF / Engulfing 與突破確認。
    """
    # 90 天 1D 上漲資料
    d1_rows = []
    start_d1 = datetime(2026, 1, 1)
    for idx in range(90):
        dt = start_d1 + timedelta(days=idx)
        base = 20000.0 + idx * 30.0
        d1_rows.append(
            {
                "datetime": pd.Timestamp(dt),
                "open": base - 10.0,
                "high": base + 25.0,
                "low": base - 20.0,
                "close": base + 15.0,
                "volume": 50000,
            }
        )
    df_1d = pd.DataFrame(d1_rows)

    # 10 個交易日內的 5K 日盤 K 線 (08:50 ~ 13:45，每日 60 根共 600 根)
    rows_5k = []
    base_day = datetime(2026, 3, 20, 8, 50)
    price = 22500.0
    for day_off in range(10):
        cur_dt = base_day + timedelta(days=day_off)
        for bar in range(60):
            ts = cur_dt + timedelta(minutes=bar * 5)
            # 構造週期性波形：前 10 根建立 swing low，第 11-15 根急漲留下 FVG/OB，
            # 第 20 根深跌長下影 Pinbar 回測 OB，第 21-35 根突破創高
            if bar < 8:
                o, c = price, price - 4.0
                h, l = o + 6.0, c - 6.0
                price = c
            elif bar == 8:
                # Bearish candle right before impulsive up move -> Bullish OB candidate
                # Size ~25 pts so midpoint (-12.5 below open) is clean to touch without hitting sl_p
                o, c = price, price - 25.0
                h, l = o + 3.0, c - 3.0
                price = c
            elif bar in (9, 10, 11):
                # Impulsive rally leaving clean FVG
                o = price
                c = price + 42.0
                h, l = c + 4.0, o - 2.0
                price = c
            elif bar in (12, 13, 14, 15):
                # Pullback toward OB top
                o = price
                c = price - 30.0
                h, l = o + 3.0, c - 3.0
                price = c
            elif bar == 16:
                # Bullish Pinbar touching OB 50% midpoint cleanly without breaking ob.bottom
                o = price
                l = price - 18.0
                c = price + 8.0
                h = c + 3.0
                price = c
            elif bar in (17, 18, 19, 20):
                # Strong breakout confirmation & follow-through to hit TP1/TP2
                o = price
                c = price + 55.0
                h, l = c + 6.0, o - 2.0
                price = c
            else:
                drift = 4.0 if (bar % 3 != 0) else -6.0
                o = price
                c = price + drift
                h = max(o, c) + 5.0
                l = min(o, c) - 5.0
                price = c

            rows_5k.append(
                {
                    "datetime": pd.Timestamp(ts),
                    "open": round(o, 2),
                    "high": round(h, 2),
                    "low": round(l, 2),
                    "close": round(c, 2),
                    "volume": 1200,
                }
            )

    df_5k = pd.DataFrame(rows_5k)

    def _resample_from_5k(df_src: pd.DataFrame, rule: str) -> pd.DataFrame:
        tmp = df_src.set_index("datetime")
        agg = (
            tmp.resample(rule, label="right", closed="right")
            .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
            .dropna()
            .reset_index()
        )
        return agg

    return {
        "5k": df_5k,
        "15k": _resample_from_5k(df_5k, "15min"),
        "60k": _resample_from_5k(df_5k, "60min"),
        "1d": df_1d,
    }


def test_pa_detection_pinbar_tbf_engulfing():
    df = pd.DataFrame(
        [
            {"datetime": pd.Timestamp("2026-03-20 09:00"), "open": 100.0, "high": 102.0, "low": 98.0, "close": 99.0},
            # Pinbar: lower_wick=20, body=2, upper_wick=1
            {"datetime": pd.Timestamp("2026-03-20 09:05"), "open": 99.0, "high": 102.0, "low": 79.0, "close": 101.0},
            # Prev bearish trendbar
            {"datetime": pd.Timestamp("2026-03-20 09:10"), "open": 115.0, "high": 116.0, "low": 100.0, "close": 101.0},
            # Bullish TBF: sweeps prev low 100 -> 98, reverses strongly above mid (108)
            {"datetime": pd.Timestamp("2026-03-20 09:15"), "open": 100.0, "high": 114.0, "low": 98.0, "close": 113.0},
            # Prev small bearish bar
            {"datetime": pd.Timestamp("2026-03-20 09:20"), "open": 113.0, "high": 114.0, "low": 110.0, "close": 111.0},
            # Bullish Engulfing
            {"datetime": pd.Timestamp("2026-03-20 09:25"), "open": 110.5, "high": 116.0, "low": 110.0, "close": 115.5},
        ]
    )
    atr = compute_atr(df, 14)
    bull_pa, bear_pa = detect_galen_pa_arrays(df, atr)
    assert bull_pa[1] == "Pinbar"
    assert bull_pa[3] == "TBF"
    assert bull_pa[5] == "Engulfing"
    assert all(x is None for x in bear_pa)


def test_daily_trend_filter_strict_zero_lookahead():
    ds = _build_synthetic_multi_tf()
    # Corrupt last day (2026-03-31) into crash so Close < MA20,
    # while dates up to 2026-03-30 remain uptrend
    last_idx = len(ds["1d"]) - 1
    ds["1d"].loc[last_idx, "close"] = 10000.0
    last_date_str = ds["1d"].loc[last_idx, "datetime"].strftime("%Y-%m-%d")

    engine = OBRadarBacktester(ds)
    # Checking on last_date_str MUST look strictly at prior day -> still uptrend
    assert engine._check_daily_trend(last_date_str, is_long=True) is True
    # Checking on day AFTER last_date_str sees last_date_str crash -> uptrend False
    next_day = (ds["1d"].loc[last_idx, "datetime"] + timedelta(days=1)).strftime("%Y-%m-%d")
    assert engine._check_daily_trend(next_day, is_long=True) is False

    # Construct a clear 90-day downtrend to verify short trend alignment (Close <= MA20 <= MA60)
    ds_down = _build_synthetic_multi_tf()
    ds_down["1d"]["close"] = [25000.0 - idx * 40.0 for idx in range(len(ds_down["1d"]))]
    eng_down = OBRadarBacktester(ds_down)
    last_d_down = (ds_down["1d"]["datetime"].iloc[-1] + timedelta(days=1)).strftime("%Y-%m-%d")
    assert eng_down._check_daily_trend(last_d_down, is_long=False) is True
    assert eng_down._check_daily_trend(last_d_down, is_long=True) is False


def test_all_three_modes_and_compare_synthetic():
    ds = _build_synthetic_multi_tf()
    engine = OBRadarBacktester(ds, swing_window=2, min_fvg_points=2.0)

    for mode in ("resonance", "left_poi", "right_confirm"):
        cfg = OBRadarConfig(
            code="TXFR1",
            contract_type="MTX",
            start_date="2026-03-20",
            end_date="2026-03-30",
            strategy=mode,
            direction="both",
            holding_mode="day_trade",
            initial_capital=1_000_000.0,
            risk_pct=1.0,
            max_lots=4,
            exit_mode="split_tp",
            grade_filter="S+_A",
            monitor_tf="all",
            use_daily_trend_filter=True,
        )
        res = engine.run(cfg)
        assert res["status"] == "ok"
        assert res["metrics"]["total_trades"] >= 1, f"Expected trades for {mode}"
        t0 = res["trades"][0]
        assert t0["lots"] <= 4
        assert t0["lots"] >= 1
        assert "entry_indicators" in t0 and "exit_indicators" in t0
        assert "drawdown_pct" in res["equity_curve"][0]

    # Compare endpoint helper sharing datasets
    cmp_res = run_ob_radar_compare(
        OBRadarConfig(
            start_date="2026-03-20",
            end_date="2026-03-30",
            max_lots=2,
            grade_filter="S+_A",
            monitor_tf="all",
        ),
        datasets=ds,
    )
    assert cmp_res["status"] == "ok"
    assert len(cmp_res["leaderboard"]) == 3
    assert set(cmp_res["modes"].keys()) == {"resonance", "left_poi", "right_confirm"}


def test_max_lots_and_slippage_ticks():
    ds = _build_synthetic_multi_tf()
    base_cfg = OBRadarConfig(
        start_date="2026-03-20",
        end_date="2026-03-30",
        strategy="resonance",
        grade_filter="S+_A",
        initial_capital=10_000_000.0,
        risk_pct=2.0,
        max_lots=2,
        slippage_ticks=0.0,
    )
    res_no_slip = run_ob_radar_backtest(base_cfg, datasets=ds)
    assert res_no_slip["metrics"]["total_trades"] > 0
    assert all(t["lots"] == 2 for t in res_no_slip["trades"])

    slip_cfg = OBRadarConfig(
        start_date="2026-03-20",
        end_date="2026-03-30",
        strategy="resonance",
        grade_filter="S+_A",
        initial_capital=10_000_000.0,
        risk_pct=2.0,
        max_lots=2,
        slippage_ticks=2.0,
    )
    res_slip = run_ob_radar_backtest(slip_cfg, datasets=ds)
    # Applying adverse slippage lowers net profit vs zero slippage (for same trades)
    assert res_slip["metrics"]["net_profit"] < res_no_slip["metrics"]["net_profit"]


def test_ob_radar_fastapi_routes(monkeypatch):
    ds = _build_synthetic_multi_tf()
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test_ob.db")
        conn = sqlite3.connect(db_path)
        for tf, table in [("5k", "futures5k"), ("15k", "futures15k"), ("60k", "futures60k"), ("1d", "futures1d")]:
            df = ds[tf].copy()
            df["code"] = "TXFR1"
            df["ts"] = df["datetime"].dt.strftime("%Y-%m-%d %H:%M:%S")
            df[["code", "ts", "open", "high", "low", "close", "volume"]].to_sql(
                table, conn, index=False, if_exists="replace"
            )
        conn.close()

        monkeypatch.setattr(main_mod, "get_db_path", lambda: db_path)
        client = TestClient(main_mod.app)

        r_page = client.get("/smc_backtest")
        assert r_page.status_code == 200
        assert "OB 觸及即時雷達" in r_page.text

        payload = {
            "code": "TXFR1",
            "contract_type": "MTX",
            "start_date": "2026-03-20",
            "end_date": "2026-03-30",
            "strategy": "resonance",
            "grade_filter": "S+_A",
            "max_lots": 2,
        }
        r_bt = client.post("/api/ob-radar/backtest", json=payload)
        assert r_bt.status_code == 200
        d_bt = r_bt.json()
        assert d_bt["status"] == "ok"
        assert d_bt["metrics"]["total_trades"] >= 1

        r_cmp = client.post("/api/ob-radar/backtest/compare", json=payload)
        assert r_cmp.status_code == 200
        d_cmp = r_cmp.json()
        assert d_cmp["status"] == "ok"
        assert len(d_cmp["leaderboard"]) == 3
