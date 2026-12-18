# -*- coding: utf-8 -*-
"""
Unit, Optimizer & API tests for the Upgraded SMC Strategy Backtest (`/smc_backtest`).
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import tx_backtest as tb
from app.main import app


def _make_merged_df(rows_spec):
    """Build a minimal df_merged compatible with SMCBacktestSimulator."""
    records = []
    for dt, o, h, l, c, sess, kw in rows_spec:
        rec = {
            "datetime": dt,
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
            "volume": 100,
            "session": sess,
            "htf_sweep_low": False,
            "htf_sweep_high": False,
            "htf_ob_bullish_top": np.nan,
            "htf_ob_bullish_bottom": np.nan,
            "htf_ob_bearish_top": np.nan,
            "htf_ob_bearish_bottom": np.nan,
            "htf_pdh": np.nan,
            "htf_pdl": np.nan,
            "htf_last_pivot_h": np.nan,
            "htf_last_pivot_l": np.nan,
            "ltf_choch_bullish": False,
            "ltf_choch_bearish": False,
            "ltf_fvg_bullish": False,
            "ltf_fvg_bearish": False,
            "ltf_fvg_bull_top": np.nan,
            "ltf_fvg_bull_bottom": np.nan,
            "ltf_fvg_bear_top": np.nan,
            "ltf_fvg_bear_bottom": np.nan,
            "last_pivot_h": np.nan,
            "last_pivot_l": np.nan,
        }
        rec.update(kw)
        records.append(rec)
    return pd.DataFrame(records)


def test_limit_pullback_fill_expire_and_invalidate():
    """Verify limit_pullback fills ONLY when price pulls back, expires after wait_bars, or invalidates on SL."""
    base = datetime(2026, 12, 16, 9, 10)
    # Case 1: Signal at bar 2 with OB [19990..20000], bar 2 closes at 20015 (above OB top 20000).
    # Bar 3 stays above 20005 (no fill), Bar 4 pulls back low=19998 (FILLS at 20000!), Bar 5 hits TP=20060.
    rows_fill = [
        (base + timedelta(minutes=0), 20000, 20005, 19995, 20000, "day", {}),
        (base + timedelta(minutes=1), 20000, 20006, 19988, 20002, "day", {
            "htf_sweep_low": True, "htf_ob_bullish_top": 20000.0, "htf_ob_bullish_bottom": 19990.0
        }),
        (base + timedelta(minutes=2), 20002, 20018, 20002, 20015, "day", {
            "ltf_choch_bullish": True, "last_pivot_h": 20010.0
        }),
        (base + timedelta(minutes=3), 20015, 20020, 20006, 20012, "day", {}),
        (base + timedelta(minutes=4), 20012, 20016, 19998, 20010, "day", {}),  # Touches 20000 -> fill!
        (base + timedelta(minutes=5), 20010, 20070, 20008, 20065, "day", {}),  # TP hit!
    ]
    sim1 = tb.SMCBacktestSimulator(_make_merged_df(rows_fill), contract_type="MTX")
    m1, t1, c1 = sim1.run_strategy("unicorn_model", rr_ratio=2.0, min_sl=20.0, entry_mode="limit_pullback", limit_wait_bars=5)
    assert len(t1) == 1
    assert t1[0]["entry_time"] == str(base + timedelta(minutes=4))
    assert t1[0]["entry_price"] == 20000.0
    assert m1["order_stats"]["filled"] == 1
    assert m1["order_stats"]["fill_rate"] == 100.0
    assert "drawdown_pct" in c1[-1]

    # Case 2: Never pulls back within limit_wait_bars=2 -> expires!
    rows_exp = [
        (base + timedelta(minutes=0), 20000, 20005, 19995, 20000, "day", {}),
        (base + timedelta(minutes=1), 20000, 20006, 19988, 20002, "day", {
            "htf_sweep_low": True, "htf_ob_bullish_top": 20000.0, "htf_ob_bullish_bottom": 19990.0
        }),
        (base + timedelta(minutes=2), 20002, 20018, 20002, 20015, "day", {"ltf_choch_bullish": True}),
        (base + timedelta(minutes=3), 20015, 20020, 20010, 20018, "day", {}),
        (base + timedelta(minutes=4), 20018, 20025, 20012, 20022, "day", {}),
        (base + timedelta(minutes=5), 20022, 20030, 19995, 20000, "day", {}),  # Too late (idx 5 > 2 + 2)
    ]
    sim2 = tb.SMCBacktestSimulator(_make_merged_df(rows_exp), contract_type="MTX")
    m2, t2, _ = sim2.run_strategy("unicorn_model", rr_ratio=2.0, min_sl=20.0, entry_mode="limit_pullback", limit_wait_bars=2)
    assert len(t2) == 0
    assert m2["order_stats"]["expired"] == 1
    assert m2["order_stats"]["filled"] == 0

    # Case 3: Gaps below SL on next bar -> invalidated before fill!
    rows_inv = [
        (base + timedelta(minutes=0), 20000, 20005, 19995, 20000, "day", {}),
        (base + timedelta(minutes=1), 20000, 20006, 19988, 20002, "day", {
            "htf_sweep_low": True, "htf_ob_bullish_top": 20000.0, "htf_ob_bullish_bottom": 19990.0
        }),
        (base + timedelta(minutes=2), 20002, 20018, 20002, 20015, "day", {"ltf_choch_bullish": True}),
        (base + timedelta(minutes=3), 19975, 19985, 19970, 19980, "day", {}),  # <= SL 19980 -> invalidated!
    ]
    sim3 = tb.SMCBacktestSimulator(_make_merged_df(rows_inv), contract_type="MTX")
    m3, t3, _ = sim3.run_strategy("unicorn_model", rr_ratio=2.0, min_sl=20.0, entry_mode="limit_pullback", limit_wait_bars=5)
    assert len(t3) == 0
    assert m3["order_stats"]["invalidated"] == 1


def test_unicorn_timeout_across_days_and_market_slippage():
    """Verify 30-min setup timeout uses total_seconds() across days, and market mode + max_lots + slippage + session close."""
    d1 = datetime(2026, 12, 15, 9, 10)
    d2 = datetime(2026, 12, 16, 9, 15)  # 1 day + 5 min later: .seconds would be 300s (BUG!), total_seconds > 1800s!
    rows_timeout = [
        (d1, 20000, 20005, 19995, 20000, "day", {}),
        (d1 + timedelta(minutes=1), 20000, 20005, 19990, 20002, "day", {
            "htf_sweep_low": True, "htf_ob_bullish_top": 20000.0, "htf_ob_bullish_bottom": 19990.0
        }),
        (d2, 20005, 20020, 20002, 20015, "day", {"ltf_choch_bullish": True}),
    ]
    sim_to = tb.SMCBacktestSimulator(_make_merged_df(rows_timeout), contract_type="MTX")
    _, t_to, _ = sim_to.run_strategy("unicorn_model", entry_mode="market")
    assert len(t_to) == 0  # Setup must expire across 24h+ gap!

    # Market mode + max_lots + slippage + close_at_session_end timestamp precision
    b = datetime(2026, 12, 16, 13, 40)
    rows_mkt = [
        (b + timedelta(minutes=0), 20000, 20005, 19995, 20000, "day", {}),
        (b + timedelta(minutes=1), 20000, 20006, 19988, 20002, "day", {
            "htf_sweep_low": True, "htf_ob_bullish_top": 20000.0, "htf_ob_bullish_bottom": 19990.0
        }),
        (b + timedelta(minutes=2), 20002, 20018, 20002, 20015, "day", {"ltf_choch_bullish": True}),
        (b + timedelta(minutes=5), 20015, 20030, 20010, 20025, "day", {}),
        (datetime(2026, 12, 16, 15, 0), 20030, 20035, 20025, 20032, "night", {}),
    ]
    sim_m = tb.SMCBacktestSimulator(_make_merged_df(rows_mkt), contract_type="MTX")
    sim_m.risk_pct = 0.05
    m0, t0, _ = sim_m.run_strategy("unicorn_model", rr_ratio=5.0, min_sl=30.0, entry_mode="market", max_lots=2, slippage_ticks=0.0, close_at_session_end=True)
    m2, t2, _ = sim_m.run_strategy("unicorn_model", rr_ratio=5.0, min_sl=30.0, entry_mode="market", max_lots=2, slippage_ticks=2.0, close_at_session_end=True)

    assert len(t0) == 1
    assert t0[0]["lots"] == 2
    assert t0[0]["entry_price"] == 20015.0
    # Must close at 13:45 (prev_bar), NOT 15:00!
    assert t0[0]["exit_time"] == str(b + timedelta(minutes=5))
    assert t0[0]["reason"] == "日盤結束強制平倉"
    assert pytest.approx(t0[0]["net_pnl"] - t2[0]["net_pnl"], abs=2.0) == 400.0
    assert "calmar_ratio" in m0
    assert "by_session" in m0["breakdown"]


def test_smc_optimizer_and_routes(monkeypatch):
    base = datetime(2026, 12, 16, 9, 10)
    rows = [
        (base + timedelta(minutes=0), 20000, 20005, 19995, 20000, "day", {}),
        (base + timedelta(minutes=1), 20000, 20006, 19988, 20002, "day", {
            "htf_sweep_low": True, "htf_ob_bullish_top": 20000.0, "htf_ob_bullish_bottom": 19990.0
        }),
        (base + timedelta(minutes=2), 20002, 20018, 20002, 20015, "day", {"ltf_choch_bullish": True}),
        (base + timedelta(minutes=3), 20015, 20016, 19998, 20010, "day", {}),
        (base + timedelta(minutes=4), 20010, 20070, 20008, 20065, "day", {}),
    ]
    df_merged = _make_merged_df(rows)

    with pytest.raises(ValueError, match="超過上限"):
        tb.run_parameter_optimization(
            df_merged,
            rr_list=[1.5, 2.0, 2.5, 3.0, 3.5, 4.0],
            min_sl_list=[15, 20, 25, 30, 35, 40, 45],
            tp_mode_list=["rr", "opposite_ob", "opposite_swing"],
            entry_mode_list=["limit_pullback", "market"],
            max_combinations=240,
        )

    best_rr, best_sl, best_m, opt_res = tb.run_parameter_optimization(
        df_merged,
        strategy_name="unicorn_model",
        rr_list=[2.0, 3.0],
        min_sl_list=[20, 25],
        tp_mode_list=["rr"],
        entry_mode_list=["limit_pullback"],
        min_trades=0,
    )
    assert len(opt_res) == 4
    assert "calmar" in opt_res[0]
    assert "fill_rate" in opt_res[0]

    # Route tests without triggering lifespan
    monkeypatch.setattr("tx_backtest.load_real_data", lambda **kwargs: (df_merged.copy(), df_merged.copy()))
    monkeypatch.setattr("tx_backtest.TaiwanFuturesSMCEngine.calculate_smc_htf_5k", lambda df: df)
    monkeypatch.setattr("tx_backtest.TaiwanFuturesSMCEngine.align_and_merge_timeframes", lambda d1, d5: df_merged.copy())

    client = TestClient(app)
    r_page = client.get("/smc_backtest")
    assert r_page.status_code == 200
    assert "OB 觸及即時雷達" in r_page.text

    r_dash = client.get("/")
    assert r_dash.status_code == 200
    assert "/smc_backtest" in r_dash.text
    assert 'data-tab="backtest"' not in r_dash.text

    r_bt = client.post("/api/backtest", json={
        "strategies": ["unicorn_model", "silver_bullet"],
        "entry_mode": "limit_pullback",
        "limit_wait_bars": 15,
        "max_lots": 2,
        "slippage_ticks": 0.5,
        "close_at_session_end": True,
    })
    assert r_bt.status_code == 200, r_bt.text
    bt_j = r_bt.json()
    assert bt_j["success"] is True
    assert "order_stats" in bt_j["results"]["unicorn_model"]
    assert "breakdown" in bt_j["results"]["unicorn_model"]

    r_opt = client.post("/api/backtest/optimize", json={
        "strategy": "silver_bullet",
        "rr_list": [2.0, 3.0],
        "min_sl_list": [20],
        "tp_mode_list": ["rr"],
        "entry_mode_list": ["limit_pullback"],
        "min_trades": 0,
    })
    assert r_opt.status_code == 200, r_opt.text
    assert len(r_opt.json()["opt_results"]) == 2

    r_400 = client.post("/api/backtest/optimize", json={
        "strategy": "unicorn_model",
        "rr_list": [1.5, 2.0, 2.5, 3.0, 3.5, 4.0],
        "min_sl_list": [15, 20, 25, 30, 35, 40, 45],
        "tp_mode_list": ["rr", "opposite_ob", "opposite_swing"],
        "entry_mode_list": ["limit_pullback", "market"],
    })
    assert r_400.status_code == 400
