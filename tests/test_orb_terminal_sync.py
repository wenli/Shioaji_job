"""Tests for ORB Terminal alignment with ORB Backtest UI & Engine."""

import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
import tx_backtest as tb
from app.strategy.orb_filters import FilterConfig


def _build_day_session_1k(
    include_reject_bar: bool = True,
    long_upper_wick_breakout: bool = False,
    session_date: str = "2026-04-10",
) -> pd.DataFrame:
    """建立 08:46 ~ 09:05 的日盤 1K 測試資料 (15m ORB 確立於 09:00 之後)。"""
    rows = []
    start_dt = datetime.strptime(f"{session_date} 08:46:00", "%Y-%m-%d %H:%M:%S")
    # 15 根開盤區間棒 (08:46 ~ 09:00): 區間 [22000, 22030]
    for i in range(15):
        dt = start_dt + timedelta(minutes=i)
        rows.append({
            "datetime": pd.Timestamp(dt),
            "open": 22010.0,
            "high": 22030.0 if i == 5 else 22020.0,
            "low": 22000.0 if i == 8 else 22005.0,
            "close": 22015.0,
            "volume": 100,
            "session": "day",
        })

    # 第 16 根 (09:01): 若 include_reject_bar=True，收盤突破 22035 但成交量只有 50 (低於 1.5x 量比，應遭 VolumeSpike 攔截)
    dt16 = start_dt + timedelta(minutes=15)
    if include_reject_bar:
        rows.append({
            "datetime": pd.Timestamp(dt16),
            "open": 22025.0,
            "high": 22040.0,
            "low": 22020.0,
            "close": 22038.0,
            "volume": 50,
            "session": "day",
        })
        dt17 = start_dt + timedelta(minutes=16)
    else:
        dt17 = dt16

    # 下一根: 強勢帶量突破 (量 400, 動能 > 0.05%, 高於 VWAP)
    if long_upper_wick_breakout:
        # 實體 10 點 (22030->22040)，上影線 50 點 (high=22090) -> PA 應攔截
        rows.append({
            "datetime": pd.Timestamp(dt17),
            "open": 22030.0,
            "high": 22090.0,
            "low": 22028.0,
            "close": 22045.0,
            "volume": 400,
            "session": "day",
        })
    else:
        rows.append({
            "datetime": pd.Timestamp(dt17),
            "open": 22025.0,
            "high": 22048.0,
            "low": 22022.0,
            "close": 22046.0,
            "volume": 400,
            "session": "day",
        })

    return pd.DataFrame(rows)


def test_realtime_orb_sl_modes_match_backtest_simulator():
    df_entry = _build_day_session_1k(include_reject_bar=False)
    df_exit = pd.concat(
        [
            df_entry,
            pd.DataFrame([
                {
                    "datetime": pd.Timestamp("2026-04-10 13:45:00"),
                    "open": 22050.0,
                    "high": 22055.0,
                    "low": 22040.0,
                    "close": 22050.0,
                    "volume": 200,
                    "session": "day",
                }
            ]),
        ],
        ignore_index=True,
    )
    sim = tb.ORBBacktestSimulator(df_exit, start_capital=1_000_000.0, contract_type="MTX")
    fc = FilterConfig(
        enable_volume_spike=True,
        vol_spike_ratio=1.5,
        vol_ma_period=10,
        enable_momentum=True,
        mom_day_pct=0.0005,
        enable_vwap=True,
        enable_over_extension=False,
        enable_price_action=False,
        enable_range_structure=False,
    )

    for sl_mode in ("atr_dynamic", "bar_extreme", "range_edge", "fixed_points"):
        _, trades, _ = sim.run_strategy(
            orb_probe_minutes=15,
            orb_breakout_ticks=5,
            rr_ratio=3.0,
            session_filter="day",
            orb_atr_period=14,
            orb_atr_multiplier=1.5,
            sl_mode=sl_mode,
            min_sl_points=20.0,
            fixed_sl_points=30.0,
            filter_config=fc,
            max_lots=2,
            slippage_ticks=1.0,
        )
        assert len(trades) == 1, f"Expected 1 trade for sl_mode={sl_mode}"

        rt = tb.calculate_realtime_orb_status(
            df_entry,
            orb_probe_minutes=15,
            orb_breakout_ticks=5,
            session_filter="day",
            orb_atr_period=14,
            orb_atr_multiplier=1.5,
            filter_config=fc,
            rr_ratio=3.0,
            sl_mode=sl_mode,
            min_sl_points=20.0,
            fixed_sl_points=30.0,
            contract_type="MTX",
            start_capital=1_000_000.0,
            risk_pct=0.01,
            max_lots=2,
            slippage_ticks=1.0,
            is_forming_last_bar=False,
        )
        assert rt["breakout_status"] == 1
        sig = rt["confirmed_signal"]
        assert sig is not None
        assert sig["entry_price"] == trades[0]["entry_price"]
        assert sig["sl"] == pytest.approx(trades[0]["stop_loss"], abs=0.05)
        assert sig["tp"] == pytest.approx(trades[0]["take_profit"], abs=0.05)
        assert sig["lots"] == trades[0]["lots"]


def test_realtime_orb_6_filters_retry_and_forming_pre_alert():
    # 1. PriceActionFilter uses real bar_high / bar_low
    df_wick = _build_day_session_1k(include_reject_bar=False, long_upper_wick_breakout=True)
    fc_pa = FilterConfig(
        enable_volume_spike=True,
        vol_spike_ratio=1.2,
        enable_momentum=True,
        mom_day_pct=0.0003,
        enable_vwap=True,
        enable_over_extension=False,
        enable_price_action=True,
        min_body_ratio=0.4,
        max_shadow_ratio=0.5,
        enable_range_structure=False,
    )
    rt_pa = tb.calculate_realtime_orb_status(df_wick, filter_config=fc_pa, is_forming_last_bar=False)
    assert rt_pa["breakout_status"] == 0
    assert rt_pa["rejected_event"] is not None
    assert rt_pa["rejected_event"]["filter_checks"]["price_action"]["status"] == "REJECTED"

    # 2. OpeningRangeStructureFilter (#6) rejects when range exceeds max_range_atr_mult
    df_clean = _build_day_session_1k(include_reject_bar=False, long_upper_wick_breakout=False)
    fc_rng = FilterConfig(
        enable_volume_spike=False,
        enable_momentum=False,
        enable_vwap=False,
        enable_over_extension=False,
        enable_price_action=False,
        enable_range_structure=True,
        min_range_atr_mult=0.1,
        max_range_atr_mult=0.5,  # range=30 > 0.5 * atr (~7.5) -> reject
    )
    rt_rng = tb.calculate_realtime_orb_status(df_clean, filter_config=fc_rng, is_forming_last_bar=False)
    assert rt_rng["breakout_status"] == 0
    assert rt_rng["rejected_event"]["filter_checks"]["range_structure"]["status"] == "REJECTED"

    # 3. retry_after_filter_reject=False locks session vs True allows next bar
    df_retry = _build_day_session_1k(include_reject_bar=True, long_upper_wick_breakout=False)
    fc_basic = FilterConfig(
        enable_volume_spike=True,
        vol_spike_ratio=1.5,
        vol_ma_period=10,
        enable_momentum=True,
        mom_day_pct=0.0005,
        enable_vwap=True,
        enable_over_extension=False,
        enable_price_action=False,
        enable_range_structure=False,
    )
    rt_locked = tb.calculate_realtime_orb_status(
        df_retry, filter_config=fc_basic, retry_after_filter_reject=False, is_forming_last_bar=False
    )
    assert rt_locked["breakout_status"] == 0
    assert rt_locked["session_locked"] is True

    rt_retried = tb.calculate_realtime_orb_status(
        df_retry, filter_config=fc_basic, retry_after_filter_reject=True, is_forming_last_bar=False
    )
    assert rt_retried["breakout_status"] == 1
    assert rt_retried["confirmed_signal"] is not None
    assert rt_retried["reject_count"] == 1

    # 4. Forming last bar emits pre_alert without emitting confirmed_signal until bar closes
    rt_forming = tb.calculate_realtime_orb_status(
        df_clean, filter_config=fc_basic, is_forming_last_bar=True
    )
    assert rt_forming["confirmed_signal"] is None
    assert rt_forming["pre_alert"] is not None
    assert rt_forming["pre_alert"]["passed_preview"] is True

    # 5. session_filter='night' blocks day breakout
    rt_night_only = tb.calculate_realtime_orb_status(
        df_clean, session_filter="night", filter_config=fc_basic, is_forming_last_bar=False
    )
    assert rt_night_only["session_allowed"] is False
    assert rt_night_only["breakout_status"] == 0


def test_session_vwap_resets_across_sessions():
    df_day = _build_day_session_1k(include_reject_bar=False, session_date="2026-04-10")
    df_night = pd.DataFrame([
        {
            "datetime": pd.Timestamp("2026-04-10 15:01:00"),
            "open": 21000.0,
            "high": 21010.0,
            "low": 20990.0,
            "close": 21000.0,
            "volume": 200,
            "session": "night",
        }
    ])
    combined = pd.concat([df_day, df_night], ignore_index=True)
    series = tb.get_historical_vwap_series(combined)
    assert len(series) == len(combined)
    # Night session first bar VWAP resets to ~21000 instead of inheriting ~22015 from day session
    assert abs(series[-1]["value"] - 21000.0) < 1.0


def test_orb_terminal_routes_and_ws_full_params():
    client = TestClient(main_mod.app)

    r_orb = client.get("/orb_terminal")
    assert r_orb.status_code == 200
    assert "orb_strategy_prefs_v1" in r_orb.text
    assert "update_orb_params" in r_orb.text
    assert "day15_gold" in r_orb.text
    assert "mf-pa-en" in r_orb.text
    assert "mf-rng-en" in r_orb.text

    r_bt = client.get("/orb_backtest")
    assert r_bt.status_code == 200
    assert "orb_strategy_prefs_v1" in r_bt.text

    r_live = client.get("/live")
    assert r_live.status_code == 200

    with client.websocket_connect("/api/live/ws") as ws:
        welcome = ws.receive_json()
        assert welcome["type"] == "status"

        ws.send_json({
            "action": "update_orb_params",
            "params": {
                "orb_probe_minutes": 30,
                "rr_ratio": 1.5,
                "sl_mode": "range_edge",
                "session_filter": "day",
                "contract_type": "TX",
                "retry_after_filter_reject": False,
                "filter_config": {
                    "enable_price_action": True,
                    "enable_range_structure": True,
                    "min_range_atr_mult": 0.3,
                    "max_range_atr_mult": 2.5,
                },
            },
        })
        ack = ws.receive_json()
        assert ack["type"] == "orb_params_updated"
        assert ack["params"]["orb_probe_minutes"] == 30
        assert ack["params"]["sl_mode"] == "range_edge"
        assert ack["params"]["contract_type"] == "TX"
        assert ack["params"]["retry_after_filter_reject"] is False
        assert ack["params"]["filter_config"]["enable_price_action"] is True
        assert ack["params"]["filter_config"]["enable_range_structure"] is True
