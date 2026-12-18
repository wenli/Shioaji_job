# -*- coding: utf-8 -*-
"""
Unit, Optimizer & API tests for the Upgraded ORB Strategy Backtest (`/orb_backtest`).
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import tx_backtest as tb
from app.main import app
from app.strategy.orb_filters import FilterConfig


def _build_session_bars(
    start_dt: datetime,
    bars: list,
    session_name: str = "day",
):
    rows = []
    for idx, (o, h, l, c, v) in enumerate(bars):
        rows.append(
            {
                "datetime": start_dt + timedelta(minutes=idx),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": int(v),
                "session": session_name,
            }
        )
    return rows


def test_vwap_resets_per_session():
    """Day 2 must reset VWAP instead of accumulating Day 1 prices/volumes."""
    # Day 1 at ~20000 with huge volume
    d1_bars = [(20000, 20010, 19990, 20000, 5000) for _ in range(16)]
    d1_bars.append((20000, 20030, 19995, 20025, 200))

    # Day 2 gaps up to 25000; opening range [24990..25010], then breakout bar at 25025 (above Day 2 VWAP ~25000,
    # even if Day 1 had 80k volume at 20000). What if Day 2 gaps DOWN to 15000 and breaks UP above ORB?
    # With buggy cumulative VWAP, VWAP would stay near 20000 -> LONG rejected!
    # With session-reset VWAP, Day 2 VWAP is ~15000 -> LONG passes!
    d2_bars = [(15000, 15010, 14990, 15000, 100) for _ in range(16)]
    d2_bars.append((15000, 15040, 14998, 15035, 300))  # breakout above 15010 + 5 = 15015
    d2_bars.append((15035, 15050, 15030, 15045, 100))

    rows = _build_session_bars(datetime(2026, 12, 15, 8, 45), d1_bars, "day") + _build_session_bars(
        datetime(2026, 12, 16, 8, 45), d2_bars, "day"
    )
    df = pd.DataFrame(rows)

    sim = tb.ORBBacktestSimulator(df, start_capital=1_000_000.0, contract_type="MTX")
    cfg = FilterConfig(
        enable_volume_spike=False,
        enable_momentum=False,
        enable_vwap=True,
        enable_over_extension=False,
        enable_price_action=False,
        enable_range_structure=False,
    )
    metrics, trades, _ = sim.run_strategy(
        orb_probe_minutes=15,
        orb_breakout_ticks=5,
        rr_ratio=2.0,
        session_filter="day",
        filter_config=cfg,
    )
    day2_trades = [t for t in trades if str(t["entry_time"]).startswith("2026-12-16")]
    assert len(day2_trades) == 1
    # Day 2 VWAP must be near 15000, NOT dragged up to ~19900 by Day 1
    assert day2_trades[0]["entry_indicators"]["vwap"] < 15100.0


def test_price_action_filter_receives_bar_high_low():
    """Shooting star breakout bar (long upper shadow) must be rejected when enable_price_action=True."""
    bars = [(20000, 20010, 19990, 20000, 100) for _ in range(16)]
    # Bar 16: open=20000, close=20020 (body=20), high=20080 (upper_shadow=60 > 0.5*20), low=19998
    bars.append((20000, 20080, 19998, 20020, 300))
    bars.append((20020, 20030, 20015, 20025, 100))

    df = pd.DataFrame(_build_session_bars(datetime(2026, 12, 16, 8, 45), bars, "day"))
    sim = tb.ORBBacktestSimulator(df, start_capital=1_000_000.0, contract_type="MTX")

    cfg_pa_off = FilterConfig(
        enable_volume_spike=False,
        enable_momentum=False,
        enable_vwap=False,
        enable_over_extension=False,
        enable_price_action=False,
        enable_range_structure=False,
    )
    _, trades_off, _ = sim.run_strategy(
        orb_probe_minutes=15, orb_breakout_ticks=5, filter_config=cfg_pa_off
    )
    assert len(trades_off) == 1

    cfg_pa_on = FilterConfig(
        enable_volume_spike=False,
        enable_momentum=False,
        enable_vwap=False,
        enable_over_extension=False,
        enable_price_action=True,
        min_body_ratio=0.3,
        max_shadow_ratio=0.5,
        enable_range_structure=False,
    )
    metrics_on, trades_on, _ = sim.run_strategy(
        orb_probe_minutes=15, orb_breakout_ticks=5, filter_config=cfg_pa_on
    )
    assert len(trades_on) == 0
    assert metrics_on["filter_stats"]["reject_by_filter"]["PriceAction"] >= 1


def test_retry_after_filter_reject_vs_lockout():
    """Bar A rejected on low vol; Bar B passes on high vol -> enters when retry=True, blocked when False."""
    bars = [(20000, 20010, 19990, 20000, 100) for _ in range(16)]
    # Bar 16: breakout at 20020 with low volume (50 < 1.5x MA) -> rejected
    bars.append((20000, 20022, 19998, 20020, 50))
    # Bar 17: breakout at 20025 with high volume (300 >= 1.5x MA) -> passes
    bars.append((20018, 20028, 20016, 20025, 300))
    bars.append((20025, 20035, 20020, 20030, 100))

    df = pd.DataFrame(_build_session_bars(datetime(2026, 12, 16, 8, 45), bars, "day"))
    sim = tb.ORBBacktestSimulator(df, start_capital=1_000_000.0, contract_type="MTX")
    cfg = FilterConfig(
        enable_volume_spike=True,
        vol_spike_ratio=1.5,
        vol_ma_period=10,
        enable_momentum=False,
        enable_vwap=False,
        enable_over_extension=False,
        enable_price_action=False,
        enable_range_structure=False,
    )

    m_retry, t_retry, _ = sim.run_strategy(
        orb_probe_minutes=15,
        orb_breakout_ticks=5,
        filter_config=cfg,
        retry_after_filter_reject=True,
    )
    assert len(t_retry) == 1
    assert m_retry["filter_stats"]["reject_by_filter"]["VolumeSpike"] == 1
    assert m_retry["filter_stats"]["total_signals"] == 2

    m_lock, t_lock, _ = sim.run_strategy(
        orb_probe_minutes=15,
        orb_breakout_ticks=5,
        filter_config=cfg,
        retry_after_filter_reject=False,
    )
    assert len(t_lock) == 0
    assert m_lock["filter_stats"]["total_signals"] == 1


def test_max_lots_slippage_and_diagnostics():
    """Verify max_lots cap, slippage impact, drawdown_pct curve, breakdowns, and real filter_details."""
    day_bars = [(20000, 20010, 19990, 20000, 100) for _ in range(16)]
    day_bars.append((20005, 20028, 20002, 20025, 300))  # Long breakout
    day_bars.append((20025, 20042, 20020, 20040, 150))  # Time exit at session end

    night_bars = [(20040, 20050, 20030, 20040, 100) for _ in range(16)]
    night_bars.append((20035, 20038, 20012, 20015, 300))  # Short breakout
    night_bars.append((20015, 20020, 19995, 20000, 150))  # Time exit

    rows = _build_session_bars(datetime(2026, 12, 16, 8, 45), day_bars, "day") + _build_session_bars(
        datetime(2026, 12, 16, 15, 0), night_bars, "night"
    )
    df = pd.DataFrame(rows)

    sim = tb.ORBBacktestSimulator(df, start_capital=1_000_000.0, contract_type="MTX")
    sim.risk_pct = 0.05  # Would calculate > 2 lots without cap
    cfg = FilterConfig(
        enable_volume_spike=True,
        vol_spike_ratio=1.2,
        vol_ma_period=10,
        enable_momentum=True,
        mom_day_pct=0.0005,
        mom_night_pct=0.0003,
        enable_vwap=True,
        enable_over_extension=True,
        enable_price_action=False,
        enable_range_structure=False,
    )

    m0, t0, c0 = sim.run_strategy(
        orb_probe_minutes=15,
        orb_breakout_ticks=5,
        rr_ratio=5.0,  # Avoid TP hit so time exit occurs cleanly
        sl_mode="fixed_points",
        fixed_sl_points=50.0,
        filter_config=cfg,
        max_lots=2,
        slippage_ticks=0.0,
    )
    m2, t2, _ = sim.run_strategy(
        orb_probe_minutes=15,
        orb_breakout_ticks=5,
        rr_ratio=5.0,
        sl_mode="fixed_points",
        fixed_sl_points=50.0,
        filter_config=cfg,
        max_lots=2,
        slippage_ticks=2.0,
    )

    assert len(t0) == 2
    assert all(t["lots"] == 2 for t in t0)
    # 2 ticks slippage per side = 4 pts round-trip * 50 NT$/pt * 2 lots = 400 NT$ per trade
    diff_trade0 = t0[0]["net_pnl"] - t2[0]["net_pnl"]
    assert pytest.approx(diff_trade0, abs=2.0) == 400.0

    # Check curve & metrics diagnostics
    assert all("drawdown_pct" in pt for pt in c0)
    assert "calmar_ratio" in m0
    assert "expectancy" in m0
    assert m0["breakdown"]["by_session"]["day"]["trades"] == 1
    assert m0["breakdown"]["by_session"]["night"]["trades"] == 1
    assert m0["breakdown"]["by_direction"]["Long"]["trades"] == 1
    assert m0["breakdown"]["by_direction"]["Short"]["trades"] == 1
    assert len(m0["breakdown"]["by_year"]) == 1
    assert len(m0["breakdown"]["by_month"]) == 1
    assert len(m0["breakdown"]["by_exit_reason"]) >= 1

    fd = t0[0]["entry_indicators"]["filter_details"]
    assert fd["volume_spike"]["status"] == "PASSED"
    assert fd["volume_spike"]["vol_ratio"] is not None
    assert fd["price_action"]["status"] == "DISABLED"


def test_optimizer_custom_grid_and_limit_guard(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bars = [(20000, 20010, 19990, 20000, 100) for _ in range(16)]
    bars.append((20005, 20028, 20002, 20025, 300))
    bars.append((20025, 20060, 20020, 20055, 150))
    df = pd.DataFrame(_build_session_bars(datetime(2026, 12, 16, 8, 45), bars, "day"))

    with pytest.raises(ValueError, match="超過上限"):
        tb.run_orb_parameter_optimization(
            df,
            probe_list=[5, 10, 15, 20, 30],
            rr_list=[1.5, 2.0, 2.5, 3.0],
            vol_spike_list=[1.0, 1.2, 1.5, 2.0],
            momentum_list=[0.0002, 0.0003, 0.0005, 0.0007],
            sl_mode_list=["bar_extreme", "atr_dynamic"],
            vwap_list=[True],
            max_combinations=240,
        )

    results, json_path, md_path = tb.run_orb_parameter_optimization(
        df,
        probe_list=[15],
        rr_list=[1.5, 2.0],
        vol_spike_list=[1.2],
        momentum_list=[0.0003],
        sl_mode_list=["bar_extreme"],
        vwap_list=[True, False],
        sort_by="calmar",
        min_trades=0,
    )
    assert len(results) == 4
    assert Path(json_path).exists()
    assert Path(md_path).exists()
    assert "calmarRatio" in results[0]["summary"]
    assert "rr_ratio" in results[0]["params"]


def test_fastapi_orb_backtest_routes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    bars = [(20000, 20010, 19990, 20000, 100) for _ in range(16)]
    bars.append((20005, 20028, 20002, 20025, 300))
    bars.append((20025, 20060, 20020, 20055, 150))
    mock_df = pd.DataFrame(_build_session_bars(datetime(2026, 12, 16, 8, 45), bars, "day"))

    monkeypatch.setattr("tx_backtest.load_real_data", lambda **kwargs: (mock_df.copy(), pd.DataFrame()))

    # Create frontend path relative to original root so HTML route finds orb_backtest_ui.html
    monkeypatch.setattr("app.main.frontend_path", ROOT_DIR / "frontend")

    # IMPORTANT: Do not use `with TestClient(app):` so Shioaji lifespan is not invoked.
    client = TestClient(app)

    page_resp = client.get("/orb_backtest")
    assert page_resp.status_code == 200
    assert "ORB 策略量化回測與參數優化平台" in page_resp.text

    bt_resp = client.post(
        "/api/backtest/orb",
        json={
            "start_date": "2026-12-16",
            "end_date": "2026-12-16",
            "contract_type": "MTX",
            "session_filter": "day",
            "max_lots": 2,
            "slippage_ticks": 1.0,
            "retry_after_filter_reject": True,
            "enable_price_action": False,
            "enable_range_structure": False,
        },
    )
    assert bt_resp.status_code == 200, bt_resp.text
    bt_json = bt_resp.json()
    assert bt_json["success"] is True
    assert "filter_stats" in bt_json
    assert "breakdown" in bt_json
    assert "drawdown_pct" in bt_json["curve"][0]

    opt_resp = client.post(
        "/api/backtest/orb/optimize",
        json={
            "start_date": "2026-12-16",
            "end_date": "2026-12-16",
            "probe_list": [15],
            "rr_list": [1.5, 2.0],
            "vol_spike_list": [1.2],
            "momentum_list": [0.0003],
            "sl_mode_list": ["bar_extreme"],
            "vwap_list": [True, False],
            "sort_by": "calmar",
            "min_trades": 0,
        },
    )
    assert opt_resp.status_code == 200, opt_resp.text
    assert len(opt_resp.json()["opt_results"]) == 4

    too_many_resp = client.post(
        "/api/backtest/orb/optimize",
        json={
            "probe_list": [5, 10, 15, 20, 30],
            "rr_list": [1.5, 2.0, 2.5, 3.0],
            "vol_spike_list": [1.0, 1.2, 1.5, 2.0],
            "momentum_list": [0.0002, 0.0003, 0.0005, 0.0007],
            "sl_mode_list": ["bar_extreme", "atr_dynamic"],
            "vwap_list": [True],
        },
    )
    assert too_many_resp.status_code == 400
