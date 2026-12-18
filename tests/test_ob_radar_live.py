"""Tests for OB Radar Live Terminal Engine, FastAPI routes, and WebSocket integration."""

import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pandas as pd
from fastapi.testclient import TestClient

import app.main as main_mod
from app.realtime.ob_radar_live import (
    OBRadarLiveEngine,
    OBRadarLiveParams,
    load_warmup_datasets,
    merge_warmup_and_live,
)
from tests.test_ob_radar_backtest import _build_synthetic_multi_tf


def test_warmup_loading_and_merge_no_lookahead():
    ds = _build_synthetic_multi_tf()
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test_warmup.db")
        conn = sqlite3.connect(db_path)
        for tf, table in [("5k", "futures5k"), ("15k", "futures15k"), ("60k", "futures60k"), ("1d", "futures1d")]:
            df = ds[tf].copy()
            df["code"] = "TXFR1"
            df["ts"] = df["datetime"].dt.strftime("%Y-%m-%d %H:%M:%S")
            df[["code", "ts", "open", "high", "low", "close", "volume"]].to_sql(
                table, conn, index=False, if_exists="replace"
            )
        conn.close()

        cutoff = pd.Timestamp("2026-03-25 08:50:00")
        warmup = load_warmup_datasets(db_path, "TXFR1", cutoff)

        assert not warmup["5k"].empty
        assert (warmup["5k"]["datetime"] < cutoff).all()
        assert not warmup["1d"].empty
        assert (warmup["1d"]["datetime"] < pd.Timestamp("2026-03-25 00:00:00")).all()

        live_df = ds["5k"][ds["5k"]["datetime"] >= cutoff].head(10).copy()
        merged = merge_warmup_and_live(warmup["5k"], live_df, max_rows=500)
        assert merged["datetime"].is_monotonic_increasing
        assert merged["datetime"].iloc[-1] == live_df["datetime"].iloc[-1]


def test_ob_radar_live_engine_hybrid_timing_and_filters():
    ds = _build_synthetic_multi_tf()
    cutoff = pd.Timestamp("2026-03-26 08:50:00")

    warmup = {
        tf: df[df["datetime"] < (pd.Timestamp("2026-03-26 00:00:00") if tf == "1d" else cutoff)].copy()
        for tf, df in ds.items()
    }
    day_5k = ds["5k"][ds["5k"]["datetime"] >= cutoff].reset_index(drop=True)
    day_15k = ds["15k"][ds["15k"]["datetime"] >= cutoff].reset_index(drop=True)
    day_60k = ds["60k"][ds["60k"]["datetime"] >= cutoff].reset_index(drop=True)

    engine = OBRadarLiveEngine(
        params=OBRadarLiveParams(
            primary_strategy="resonance",
            enabled_strategies=["resonance", "left_poi", "right_confirm"],
            use_daily_trend_filter=True,
            direction="both",
        ),
        warmup_datasets=warmup,
    )

    # 1. History init on first 5 bars should return valid structure & zero live popups
    init_res = engine.evaluate(
        day_5k.iloc[:5],
        day_15k.iloc[:2],
        day_60k.iloc[:1],
        current_price=float(day_5k["close"].iloc[4]),
        current_ts=day_5k["datetime"].iloc[4],
        is_history_init=True,
    )
    assert init_res["d1_trend"]["bias"] == "BULL"
    assert init_res["tf60"]["ema20"] is not None
    assert init_res["tf60"]["dr_mid"] is not None
    assert len(init_res["ema20_series_60k"]) > 0
    assert len(init_res["active_obs"]) > 0
    assert init_res["confirmed_signals"] == []
    assert init_res["pre_alerts"] == []

    # 2. Step through synthetic day bars: bar 16 is a bullish Pinbar touching OB;
    #    on bar 16 (forming), resonance pre_alert fires; on bar 17 (bar 16 closes), resonance confirmed_signal fires once.
    pre_alert_bars = []
    confirmed_events = []
    for k in range(6, 25):
        sub_5k = day_5k.iloc[:k].copy()
        last_ts = sub_5k["datetime"].iloc[-1]
        sub_15k = day_15k[day_15k["datetime"] <= last_ts].copy()
        sub_60k = day_60k[day_60k["datetime"] <= last_ts].copy()

        # Simulate two intra-bar ticks per 5k bar to verify no duplicate signals
        for _tick in range(2):
            res = engine.evaluate(
                sub_5k,
                sub_15k,
                sub_60k,
                current_price=float(sub_5k["close"].iloc[-1]),
                current_ts=last_ts,
                is_history_init=False,
            )
            if res["pre_alerts"]:
                pre_alert_bars.append((k - 1, [p["strategy"] for p in res["pre_alerts"]]))
            if res["confirmed_signals"]:
                confirmed_events.extend(res["confirmed_signals"])

    assert len(pre_alert_bars) > 0, "Expected forming-5K pre-alerts for resonance/right_confirm"
    assert len(confirmed_events) > 0, "Expected confirmed signals across left_poi / bar-close models"

    # Left POI signals must be realtime_touch; resonance/right_confirm must be bar_close
    for sig in confirmed_events:
        if sig["strategy"] == "left_poi":
            assert sig["timing"] == "realtime_touch"
        else:
            assert sig["timing"] == "bar_close"
        assert sig["lots"] >= 1
        assert sig["tp1"] != sig["entry_price"]
        assert sig["sl_price"] != sig["entry_price"]

    # Ensure no duplicate confirmed signals for identical (strategy, bar_time, direction)
    sig_keys = [(s["strategy"], s["bar_time"], s["direction"]) for s in confirmed_events]
    assert len(sig_keys) == len(set(sig_keys))


def test_daily_trend_filter_blocks_counter_trend_shorts():
    ds = _build_synthetic_multi_tf()
    cutoff = pd.Timestamp("2026-03-26 08:50:00")
    warmup = {
        tf: df[df["datetime"] < (pd.Timestamp("2026-03-26 00:00:00") if tf == "1d" else cutoff)].copy()
        for tf, df in ds.items()
    }
    engine = OBRadarLiveEngine(
        params=OBRadarLiveParams(
            direction="short",
            use_daily_trend_filter=True,
        ),
        warmup_datasets=warmup,
    )
    # 1D is strongly bullish on synthetic data -> counter-trend short must be blocked
    assert engine._passes_common_filters(pd.Timestamp("2026-03-26 10:00:00"), False, "BULL") is False
    assert engine._passes_common_filters(pd.Timestamp("2026-03-26 10:00:00"), True, "BULL") is False  # direction=short

    engine.update_params({"direction": "both", "grade_filter": "S+", "swing_window": 4})
    assert engine.params.grade_filter == "S+"
    assert engine.params.swing_window == 4


def test_live_terminal_routes_and_ws_params():
    client = TestClient(main_mod.app)

    r_live = client.get("/live")
    assert r_live.status_code == 200
    assert "OB 觸及即時雷達" in r_live.text
    assert "update_ob_radar_params" in r_live.text
    assert "ob_radar_futures_prefs_v1" in r_live.text

    # Backward compatibility with orb_terminal
    r_orb = client.get("/orb_terminal")
    assert r_orb.status_code == 200

    with client.websocket_connect("/api/live/ws") as ws:
        welcome = ws.receive_json()
        assert welcome["type"] == "status"

        ws.send_json(
            {
                "action": "update_ob_radar_params",
                "params": {
                    "primary_strategy": "left_poi",
                    "contract_type": "TX",
                    "use_daily_trend_filter": True,
                    "max_lots": 4,
                },
            }
        )
        ack = ws.receive_json()
        assert ack["type"] == "ob_radar_params_updated"
        assert ack["params"]["primary_strategy"] == "left_poi"
        assert ack["params"]["contract_type"] == "TX"
        assert ack["params"]["use_daily_trend_filter"] is True
        assert ack["params"]["max_lots"] == 4
