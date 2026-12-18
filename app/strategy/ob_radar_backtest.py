"""
OB 觸及即時雷達 · 台灣期貨 3 模型回測引擎 (TXFR1 / MTX / TX)
==================================================================
支援三大模型 (嚴格零未來函數 / Zero Look-Ahead):
1. resonance (⭐ 高勝率共振 S+/A): 60K EMA20 + 60K DR 折溢價/OB + 5K Galen Woods PA (TBF / Pinbar / Engulfing)
2. left_poi (🛡️ 左側 OB POI 掛單): 監控 1D/60K/15K/5K 未緩解 OB，回踩 50% 中軸限價進場
3. right_confirm (⚡ 右側 OB 突破確認): 近 N 根 5K 觸及未緩解 OB 後，收盤確立突破確認邊緣進場

內建機制:
- 前一日 1D 趨勢順勢濾網 (Close vs 20MA vs 60MA，嚴格前日收盤)
- 盤別過濾 (全盤 / 日盤 08:45-13:45 / 夜盤 15:00-05:00)
- 分批停利 split_tp (TP1 平一半 + 保本、TP2 追蹤) / tp1_only / tp2_only
- 最大口數限制 (max_lots) 與滑價 (slippage_ticks) 扣除手續費與期交稅
- 當沖強平 (日盤 13:45 / 夜盤 05:00) 或波段持倉 (max_hold_days)
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from app.strategy.order_block import OrderBlock, OrderBlockConfig, OrderBlockTracker

logger = logging.getLogger(__name__)

# 期貨合約規格
CONTRACT_SPECS: Dict[str, Dict[str, Any]] = {
    "MTX": {
        "name": "小台指 (MTX)",
        "point_value": 50.0,
        "fee_per_side": 20.0,
        "tax_rate": 0.00002,
        "margin": 84000.0,
    },
    "TX": {
        "name": "大台指 (TX)",
        "point_value": 200.0,
        "fee_per_side": 50.0,
        "tax_rate": 0.00002,
        "margin": 336000.0,
    },
}

DEFAULT_RR: Dict[str, Tuple[float, float]] = {
    "resonance": (1.5, 2.0),
    "left_poi": (2.0, 3.0),
    "right_confirm": (2.0, 3.0),
}

TF_PRIORITY = ["1d", "60k", "15k", "5k"]


@dataclass
class OBRadarConfig:
    code: str = "TXFR1"
    contract_type: str = "MTX"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    strategy: str = "resonance"  # "resonance" | "left_poi" | "right_confirm"
    direction: str = "both"  # "both" | "long" | "short"
    session_filter: str = "both"  # "both" | "day" | "night"
    holding_mode: str = "day_trade"  # "day_trade" | "swing"
    max_hold_days: int = 5  # 0 = unlimited (when swing)
    initial_capital: float = 1_000_000.0
    risk_pct: float = 1.0
    max_lots: int = 2  # 0 = unlimited
    slippage_ticks: float = 0.0
    exit_mode: str = "split_tp"  # "split_tp" | "tp1_only" | "tp2_only"
    rr1: Optional[float] = None
    rr2: Optional[float] = None
    breakeven_rr: float = 0.0
    use_daily_trend_filter: bool = False
    # Resonance specific
    grade_filter: str = "S+_A"  # "S+" | "S+_A"
    pa_filter: str = "all"  # "all" | "tbf_or_pin" | "tbf_only" | "pin_only"
    sl_atr_mult: float = 0.8
    # Left POI / Right Confirm specific
    monitor_tf: str = "all"  # "all" | "1d" | "60k" | "15k" | "5k"
    swing_window: int = 3
    min_fvg_points: float = 2.0
    right_confirm_lookback: int = 6

    def resolved_rr(self) -> Tuple[float, float]:
        d1, d2 = DEFAULT_RR.get(self.strategy, (1.5, 2.0))
        r1 = float(self.rr1) if self.rr1 is not None else d1
        r2 = float(self.rr2) if self.rr2 is not None else d2
        if r2 < r1:
            r2 = r1
        return r1, r2


def get_default_db_path() -> str:
    return os.getenv("DB_NAME", r"C:\Intel\Database\Shioaji-future.db")


def get_session_type(ts: pd.Timestamp) -> str:
    """回傳 'day' (08:45-14:45) 或 'night' (15:00-08:44)。"""
    hhmm = ts.hour * 100 + ts.minute
    if 845 <= hhmm <= 1445:
        return "day"
    return "night"


def get_session_key(ts: pd.Timestamp) -> str:
    """產生唯一盤別 ID，用於當沖跨盤強平判斷。"""
    hhmm = ts.hour * 100 + ts.minute
    if 845 <= hhmm <= 1445:
        return f"{ts.strftime('%Y-%m-%d')}_D"
    if hhmm >= 1500:
        return f"{ts.strftime('%Y-%m-%d')}_N"
    # 凌晨 00:00 ~ 08:44 屬於前一日 15:00 開盤的夜盤
    prev_day = (ts - timedelta(days=1)).strftime("%Y-%m-%d")
    return f"{prev_day}_N"


def get_trading_date_str(ts: pd.Timestamp) -> str:
    """取得台灣期貨所屬交易日 YYYY-MM-DD (15:00 後歸屬次日/同一夜盤起算基準)。"""
    hhmm = ts.hour * 100 + ts.minute
    if hhmm >= 1500:
        return (ts + timedelta(days=1)).strftime("%Y-%m-%d")
    return ts.strftime("%Y-%m-%d")


def is_session_close_bar(ts: pd.Timestamp) -> bool:
    """是否為當盤結束強平點位 (日盤 >= 13:45 或 夜盤 >= 05:00 且 < 08:45)。"""
    hhmm = ts.hour * 100 + ts.minute
    if 1345 <= hhmm <= 1445:
        return True
    if 500 <= hhmm < 845:
        return True
    return False


def is_near_session_end(ts: pd.Timestamp) -> bool:
    """接近收盤前最後 5 分鐘不再開新倉。"""
    hhmm = ts.hour * 100 + ts.minute
    if 1340 <= hhmm <= 1445:
        return True
    if 455 <= hhmm < 845:
        return True
    return False


def _query_table(
    conn: sqlite3.Connection,
    table: str,
    code: str,
    min_ts: Optional[str],
    max_ts: Optional[str],
) -> pd.DataFrame:
    clauses = ["code = ?"]
    params: List[Any] = [code]
    if min_ts:
        clauses.append("ts >= ?")
        params.append(min_ts)
    if max_ts:
        clauses.append("ts <= ?")
        params.append(max_ts)
    where_sql = " AND ".join(clauses)
    sql = (
        f"SELECT ts, open, high, low, close, volume "
        f"FROM {table} WHERE {where_sql} ORDER BY ts ASC"
    )
    df = pd.read_sql_query(sql, conn, params=params)
    if df.empty:
        return pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"])
    df["datetime"] = pd.to_datetime(df["ts"])
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["datetime", "open", "high", "low", "close"]).reset_index(drop=True)
    return df[["datetime", "open", "high", "low", "close", "volume"]]


def load_futures_multi_tf(
    db_path: str,
    code: str = "TXFR1",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, pd.DataFrame]:
    """從 SQLite 讀取 5k / 15k / 60k / 1d 四個時區資料，並自動前置暖機期。"""
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"找不到資料庫檔案: {db_path}")

    min_ts_intraday = None
    min_ts_1d = None
    max_ts = f"{end_date} 23:59:59" if end_date else None

    if start_date:
        sd = datetime.strptime(start_date, "%Y-%m-%d")
        # 日內時區預載 21 天以確保 60K EMA20/DR 與 OB 暖機充足
        min_ts_intraday = (sd - timedelta(days=21)).strftime("%Y-%m-%d 00:00:00")
        # 日線預載 120 天以確保 60MA 暖機充足
        min_ts_1d = (sd - timedelta(days=120)).strftime("%Y-%m-%d 00:00:00")

    conn = sqlite3.connect(db_path)
    try:
        data = {
            "5k": _query_table(conn, "futures5k", code, min_ts_intraday, max_ts),
            "15k": _query_table(conn, "futures15k", code, min_ts_intraday, max_ts),
            "60k": _query_table(conn, "futures60k", code, min_ts_intraday, max_ts),
            "1d": _query_table(conn, "futures1d", code, min_ts_1d, max_ts),
        }
    finally:
        conn.close()
    return data


def compute_atr(df: pd.DataFrame, period: int = 14) -> np.ndarray:
    """計算標準 ATR (與未來無關)。"""
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    close = df["close"].to_numpy(dtype=float)
    prev_close = np.roll(close, 1)
    prev_close[0] = close[0]
    tr = np.maximum(
        high - low,
        np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)),
    )
    return pd.Series(tr).rolling(period, min_periods=1).mean().to_numpy(dtype=float)


def detect_galen_pa_arrays(
    df_5k: pd.DataFrame, atr: np.ndarray
) -> Tuple[List[Optional[str]], List[Optional[str]]]:
    """
    向量/迴圈偵測每根 5K 的多方與空方 Galen Woods PA 型態 (無未來函數)。
    回傳 (bull_pa_list, bear_pa_list)，元素為 None 或 "TBF" / "Pinbar" / "Engulfing"。
    """
    n = len(df_5k)
    bull_pa: List[Optional[str]] = [None] * n
    bear_pa: List[Optional[str]] = [None] * n
    if n < 2:
        return bull_pa, bear_pa

    o = df_5k["open"].to_numpy(dtype=float)
    h = df_5k["high"].to_numpy(dtype=float)
    l = df_5k["low"].to_numpy(dtype=float)
    c = df_5k["close"].to_numpy(dtype=float)

    for i in range(1, n):
        rng = h[i] - l[i]
        if rng <= 0:
            continue
        body = abs(c[i] - o[i])
        upper_wick = h[i] - max(o[i], c[i])
        lower_wick = min(o[i], c[i]) - l[i]

        prev_rng = h[i - 1] - l[i - 1]
        prev_body = abs(c[i - 1] - o[i - 1])
        atr_val = max(float(atr[i]), 1.0)

        # 1. TBF (Trendbar Failure trap) - 優先權最高
        is_prev_bear_tb = (
            prev_rng >= 0.55 * atr_val
            and c[i - 1] < o[i - 1]
            and prev_body >= 0.50 * max(prev_rng, 1e-6)
        )
        is_prev_bull_tb = (
            prev_rng >= 0.55 * atr_val
            and c[i - 1] > o[i - 1]
            and prev_body >= 0.50 * max(prev_rng, 1e-6)
        )

        if is_prev_bear_tb and c[i] > o[i] and l[i] <= l[i - 1] and c[i] >= (o[i - 1] + c[i - 1]) * 0.5:
            bull_pa[i] = "TBF"
        elif is_prev_bull_tb and c[i] < o[i] and h[i] >= h[i - 1] and c[i] <= (o[i - 1] + c[i - 1]) * 0.5:
            bear_pa[i] = "TBF"

        # 2. Pinbar (強反轉長影線)
        if bull_pa[i] is None:
            if (
                lower_wick >= 2.0 * max(body, 0.5)
                and lower_wick >= 0.52 * rng
                and upper_wick <= 0.28 * rng
            ):
                bull_pa[i] = "Pinbar"
        if bear_pa[i] is None:
            if (
                upper_wick >= 2.0 * max(body, 0.5)
                and upper_wick >= 0.52 * rng
                and lower_wick <= 0.28 * rng
            ):
                bear_pa[i] = "Pinbar"

        # 3. Engulfing (外包吞噬)
        if bull_pa[i] is None:
            if (
                c[i - 1] < o[i - 1]
                and c[i] > o[i]
                and body > prev_body
                and o[i] <= c[i - 1] + 1.0
                and c[i] > o[i - 1]
            ):
                bull_pa[i] = "Engulfing"
        if bear_pa[i] is None:
            if (
                c[i - 1] > o[i - 1]
                and c[i] < o[i]
                and body > prev_body
                and o[i] >= c[i - 1] - 1.0
                and c[i] < o[i - 1]
            ):
                bear_pa[i] = "Engulfing"

    return bull_pa, bear_pa


def _pa_matches_filter(pa_name: Optional[str], pa_filter: str) -> bool:
    if pa_name is None:
        return False
    if pa_filter == "all":
        return True
    if pa_filter == "tbf_or_pin":
        return pa_name in ("TBF", "Pinbar")
    if pa_filter == "tbf_only":
        return pa_name == "TBF"
    if pa_filter == "pin_only":
        return pa_name == "Pinbar"
    return True


def prepare_daily_trend_map(df_1d: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    計算 1D 收盤價、20MA、60MA，並回傳日期鍵與指標陣列。
    注意：使用時必須嚴格讀取「date < current_bar_date」的最後已收盤日線，確保零未來函數。
    """
    if df_1d.empty:
        return np.array([]), np.array([]), np.array([]), np.array([])
    d = df_1d.copy()
    d["date_key"] = d["datetime"].dt.strftime("%Y-%m-%d")
    d = d.drop_duplicates(subset=["date_key"], keep="last").sort_values("date_key").reset_index(drop=True)
    d["ma20"] = d["close"].rolling(20, min_periods=20).mean()
    d["ma60"] = d["close"].rolling(60, min_periods=60).mean()
    return (
        d["date_key"].to_numpy(),
        d["close"].to_numpy(dtype=float),
        d["ma20"].to_numpy(dtype=float),
        d["ma60"].to_numpy(dtype=float),
    )


def prepare_60k_features(df_60k: pd.DataFrame) -> pd.DataFrame:
    """為 60K 計算 EMA20 與 24 根滾動 DR (Dealing Range) 高低中軸。"""
    if df_60k.empty:
        return pd.DataFrame()
    d = df_60k.copy().reset_index(drop=True)
    d["ema20"] = d["close"].ewm(span=20, adjust=False).mean()
    d["dr_high"] = d["high"].rolling(24, min_periods=6).max()
    d["dr_low"] = d["low"].rolling(24, min_periods=6).min()
    d["dr_mid"] = (d["dr_high"] + d["dr_low"]) * 0.5
    return d


@dataclass
class ActiveOBState:
    ob: OrderBlock
    tf: str
    formed_ns: int
    last_touch_idx: int = -1000
    touch_low: float = 0.0
    touch_high: float = 0.0
    mitigated: bool = False
    used: bool = False


class OBRadarBacktester:
    """
    期貨 3 模型回測核心。支援透過 run(config) 執行單一策略，
    也可共用已預載的 datasets 執行三模式一鍵對比，零重複查庫開銷。
    """

    def __init__(
        self,
        datasets: Dict[str, pd.DataFrame],
        swing_window: int = 3,
        min_fvg_points: float = 2.0,
    ):
        self.datasets = datasets
        self.df_5k = datasets["5k"].copy().reset_index(drop=True)
        self.df_15k = datasets["15k"].copy().reset_index(drop=True)
        self.df_60k = prepare_60k_features(datasets["60k"])
        self.df_1d = datasets["1d"].copy().reset_index(drop=True)

        # Precompute 5k ATR & PA once so multi-mode compare reuses them
        if not self.df_5k.empty:
            self.atr_5k = compute_atr(self.df_5k, 14)
            self.bull_pa, self.bear_pa = detect_galen_pa_arrays(self.df_5k, self.atr_5k)
            self.ts_ns_5k = self.df_5k["datetime"].astype("int64").to_numpy()
        else:
            self.atr_5k = np.array([])
            self.bull_pa, self.bear_pa = [], []
            self.ts_ns_5k = np.array([], dtype=np.int64)

        self.d1_dates, self.d1_close, self.d1_ma20, self.d1_ma60 = prepare_daily_trend_map(self.df_1d)
        self._ob_cache: Dict[Tuple[int, float], Dict[str, List[OrderBlock]]] = {}
        self._detect_all_obs(swing_window, min_fvg_points)

    def _detect_all_obs(self, swing_window: int, min_fvg_points: float) -> Dict[str, List[OrderBlock]]:
        key = (int(swing_window), float(min_fvg_points))
        if key in self._ob_cache:
            return self._ob_cache[key]

        ob_cfg = OrderBlockConfig(
            contract_type="MTX",
            swing_window=swing_window,
            require_fvg=True,
            min_fvg_points=min_fvg_points,
            ob_zone_mode="candle",
        )
        obs_by_tf: Dict[str, List[OrderBlock]] = {}
        for tf in TF_PRIORITY:
            df_tf = self.datasets.get(tf)
            if df_tf is None or len(df_tf) < max(8, swing_window * 2 + 3):
                obs_by_tf[tf] = []
                continue
            _, ob_list = OrderBlockTracker.detect_5k_order_blocks(df_tf, ob_cfg)
            obs_by_tf[tf] = ob_list
        self._ob_cache[key] = obs_by_tf
        return obs_by_tf

    def _check_daily_trend(self, bar_date_str: str, is_long: bool) -> bool:
        """嚴格檢查前一個已完成日線是否順勢 (close vs 20MA vs 60MA)。"""
        if len(self.d1_dates) == 0:
            return True
        idx = int(np.searchsorted(self.d1_dates, bar_date_str, side="left")) - 1
        if idx < 0:
            return False
        cl = self.d1_close[idx]
        m20 = self.d1_ma20[idx]
        m60 = self.d1_ma60[idx]
        if np.isnan(cl) or np.isnan(m20) or np.isnan(m60):
            return False
        if is_long:
            return bool(cl >= m20 and m20 >= m60)
        return bool(cl <= m20 and m20 <= m60)

    def run(self, config: OBRadarConfig) -> Dict[str, Any]:
        if self.df_5k.empty:
            return self._empty_result(config)

        spec = CONTRACT_SPECS.get(config.contract_type, CONTRACT_SPECS["MTX"])
        point_value = float(spec["point_value"])
        fee_per_side = float(spec["fee_per_side"])
        tax_rate = float(spec["tax_rate"])
        rr1, rr2 = config.resolved_rr()
        obs_by_tf = self._detect_all_obs(config.swing_window, config.min_fvg_points)

        # Build fresh OB active states sorted by formed_time
        active_obs_by_tf: Dict[str, List[ActiveOBState]] = {}
        pending_obs_by_tf: Dict[str, List[ActiveOBState]] = {}
        ob_ptr_by_tf: Dict[str, int] = {}

        for tf in TF_PRIORITY:
            states = [
                ActiveOBState(
                    ob=ob,
                    tf=tf,
                    formed_ns=int(pd.Timestamp(ob.formed_time).value),
                )
                for ob in obs_by_tf.get(tf, [])
            ]
            states.sort(key=lambda s: s.formed_ns)
            pending_obs_by_tf[tf] = states
            active_obs_by_tf[tf] = []
            ob_ptr_by_tf[tf] = 0

        # Precompute 60K pointer index per 5k bar
        if not self.df_60k.empty:
            ts60_ns = self.df_60k["datetime"].astype("int64").to_numpy()
            c60 = self.df_60k["close"].to_numpy(dtype=float)
            ema60 = self.df_60k["ema20"].to_numpy(dtype=float)
            dr_mid60 = self.df_60k["dr_mid"].to_numpy(dtype=float)
        else:
            ts60_ns = np.array([], dtype=np.int64)
            c60 = ema60 = dr_mid60 = np.array([], dtype=float)

        n5 = len(self.df_5k)
        ts5_list = self.df_5k["datetime"].tolist()
        o5 = self.df_5k["open"].to_numpy(dtype=float)
        h5 = self.df_5k["high"].to_numpy(dtype=float)
        l5 = self.df_5k["low"].to_numpy(dtype=float)
        c5 = self.df_5k["close"].to_numpy(dtype=float)

        start_ts = pd.Timestamp(config.start_date) if config.start_date else pd.Timestamp.min
        end_ts = pd.Timestamp(f"{config.end_date} 23:59:59") if config.end_date else pd.Timestamp.max

        capital = float(config.initial_capital)
        peak_capital = capital
        max_dd = 0.0
        max_dd_pct = 0.0

        equity_curve: List[Dict[str, Any]] = []
        trades: List[Dict[str, Any]] = []
        pa_stats: Dict[str, Dict[str, Any]] = {}
        tf_stats: Dict[str, Dict[str, Any]] = {}
        exit_counts: Dict[str, int] = {}

        position: Optional[Dict[str, Any]] = None
        ptr60 = -1

        target_tfs = TF_PRIORITY if config.monitor_tf == "all" else [config.monitor_tf]
        slip = max(0.0, float(config.slippage_ticks))

        def _record_equity_point(ts_obj: pd.Timestamp) -> None:
            nonlocal peak_capital, max_dd, max_dd_pct
            if capital > peak_capital:
                peak_capital = capital
            dd = peak_capital - capital
            dd_pct = (dd / peak_capital * 100.0) if peak_capital > 0 else 0.0
            if dd > max_dd:
                max_dd = dd
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct
            equity_curve.append(
                {
                    "time": ts_obj.strftime("%Y-%m-%d %H:%M"),
                    "equity": round(capital, 2),
                    "drawdown_pct": round(-dd_pct, 3),
                }
            )

        def _finalize_trade(pos: Dict[str, Any], exit_ts: pd.Timestamp, final_exit_price: float, reason_label: str, closed_lots: int) -> None:
            nonlocal capital
            is_long = pos["is_long"]
            eff_exit = (final_exit_price - slip) if is_long else (final_exit_price + slip)
            pts = (eff_exit - pos["entry_eff"]) if is_long else (pos["entry_eff"] - eff_exit)
            gross_final = pts * point_value * closed_lots
            fee_final = fee_per_side * closed_lots
            tax_final = eff_exit * point_value * closed_lots * tax_rate
            net_final = gross_final - fee_final - tax_final

            total_net = pos["realized_net"] + net_final
            total_cost = pos["entry_cost"] + pos["tp1_cost"] + fee_final + tax_final
            capital += net_final

            # Average weighted exit price
            total_lots = pos["lots"]
            if pos["tp1_done"] and pos["tp1_lots"] > 0:
                avg_exit = (pos["tp1_eff"] * pos["tp1_lots"] + eff_exit * closed_lots) / total_lots
            else:
                avg_exit = eff_exit
            avg_pts = ((avg_exit - pos["entry_eff"]) if is_long else (pos["entry_eff"] - avg_exit))

            tp1_reached = bool(pos["tp1_done"] or reason_label == "TP1 全平")
            tp2_reached = reason_label in ("TP1+TP2 達標", "TP2 達標")
            pnl_pct = (total_net / max(float(config.initial_capital), 1.0)) * 100.0

            trade_obj = {
                "trade_id": len(trades) + 1,
                "strategy": config.strategy,
                "direction": "Long" if is_long else "Short",
                "lots": total_lots,
                "entry_time": pos["entry_ts"].strftime("%Y-%m-%d %H:%M:%S"),
                "exit_time": exit_ts.strftime("%Y-%m-%d %H:%M:%S"),
                "entry_price": round(pos["entry_eff"], 2),
                "exit_price": round(avg_exit, 2),
                "stop_loss": round(pos["init_sl"], 2),
                "take_profit": round(pos["tp2"] if config.exit_mode != "tp1_only" else pos["tp1"], 2),
                "tp1": round(pos["tp1"], 2),
                "tp2": round(pos["tp2"], 2),
                "pnl_points": round(avg_pts, 2),
                "gross_pnl": round(total_net + total_cost, 2),
                "cost": round(total_cost, 2),
                "net_pnl": round(total_net, 2),
                "pnl_pct": round(pnl_pct, 2),
                "tp1_hit": tp1_reached,
                "tp2_hit": tp2_reached,
                "signal": pos["signal_label"],
                "pa_type": pos["pa_type"],
                "ob_tf": pos["ob_tf"],
                "grade": pos["grade"],
                "reason": reason_label,
                "entry_indicators": pos["entry_indicators"],
                "exit_indicators": {
                    "reason": reason_label,
                    "pnl_points": round(avg_pts, 2),
                    "tp1_hit": tp1_reached,
                    "tp2_hit": tp2_reached,
                },
            }
            trades.append(trade_obj)

            # Breakdown stats
            pa_key = pos["pa_type"] or pos["signal_label"]
            p_rec = pa_stats.setdefault(pa_key, {"trades": 0, "wins": 0, "tp1_hits": 0, "net_pnl": 0.0})
            p_rec["trades"] += 1
            if total_net > 0:
                p_rec["wins"] += 1
            if tp1_reached:
                p_rec["tp1_hits"] += 1
            p_rec["net_pnl"] += total_net

            tf_key = (pos["ob_tf"] or "60k").upper()
            t_rec = tf_stats.setdefault(tf_key, {"trades": 0, "wins": 0, "tp1_hits": 0, "net_pnl": 0.0})
            t_rec["trades"] += 1
            if total_net > 0:
                t_rec["wins"] += 1
            if tp1_reached:
                t_rec["tp1_hits"] += 1
            t_rec["net_pnl"] += total_net

            exit_counts[reason_label] = exit_counts.get(reason_label, 0) + 1
            _record_equity_point(exit_ts)

        # Record initial equity anchor before simulation
        last_recorded_day: Optional[str] = None

        for i in range(1, n5):
            ts_obj: pd.Timestamp = ts5_list[i]
            ts_ns = int(self.ts_ns_5k[i])

            # Advance 60K pointer strictly <= current 5k bar close
            while ptr60 + 1 < len(ts60_ns) and ts60_ns[ptr60 + 1] <= ts_ns:
                ptr60 += 1

            # Activate newly formed OBs strictly formed <= current 5k bar close & prune mitigated ones
            for tf in TF_PRIORITY:
                pend = pending_obs_by_tf[tf]
                ptr = ob_ptr_by_tf[tf]
                act = active_obs_by_tf[tf]
                while ptr < len(pend) and pend[ptr].formed_ns <= ts_ns:
                    act.append(pend[ptr])
                    ptr += 1
                ob_ptr_by_tf[tf] = ptr

                # Prune / mark mitigated using previous bar or current bar close
                # Keep memory bounded & clean
                kept: List[ActiveOBState] = []
                for st in act:
                    if st.mitigated or st.used:
                        continue
                    # Only mitigate OBs strictly older than current bar
                    if st.formed_ns < ts_ns:
                        if st.ob.ob_type == "BULLISH" and c5[i - 1] < st.ob.bottom:
                            st.mitigated = True
                            continue
                        if st.ob.ob_type == "BEARISH" and c5[i - 1] > st.ob.top:
                            st.mitigated = True
                            continue
                    kept.append(st)
                # Cap active pool to most recent 40 OBs per TF
                active_obs_by_tf[tf] = kept[-40:]

            # Track daily equity mark if within simulation dates
            in_range = start_ts <= ts_obj <= end_ts
            if in_range:
                day_str = ts_obj.strftime("%Y-%m-%d")
                if last_recorded_day is None:
                    _record_equity_point(ts_obj)
                    last_recorded_day = day_str

            # 1) Manage Open Position BEFORE checking new entries
            if position is not None:
                is_long = position["is_long"]
                bar_h = float(h5[i])
                bar_l = float(l5[i])
                bar_c = float(c5[i])

                # A. Check Force Close conditions (Day Trade session boundary or Swing max hold days)
                curr_sess_key = get_session_key(ts_obj)
                force_reason: Optional[str] = None
                if config.holding_mode == "day_trade":
                    if curr_sess_key != position["entry_session_key"] or is_session_close_bar(ts_obj):
                        force_reason = "當沖強平"
                elif config.max_hold_days > 0:
                    elapsed_days = (ts_obj.date() - position["entry_ts"].date()).days
                    if elapsed_days >= config.max_hold_days and is_session_close_bar(ts_obj):
                        force_reason = "到期強平"

                # Conservative intra-bar order: SL check ALWAYS runs before TP check
                sl_val = position["curr_sl"]
                sl_hit = (bar_l <= sl_val) if is_long else (bar_h >= sl_val)

                if sl_hit:
                    reason = "BE 保本平倉" if position["be_active"] else "止損出場"
                    _finalize_trade(position, ts_obj, sl_val, reason, position["rem_lots"])
                    position = None
                else:
                    # Check breakeven_rr for non-split modes
                    if (
                        config.exit_mode != "split_tp"
                        and config.breakeven_rr > 0
                        and not position["be_active"]
                    ):
                        be_trigger = (
                            position["entry_eff"] + config.breakeven_rr * position["risk_pts"]
                            if is_long
                            else position["entry_eff"] - config.breakeven_rr * position["risk_pts"]
                        )
                        if (is_long and bar_h >= be_trigger) or (not is_long and bar_l <= be_trigger):
                            position["curr_sl"] = position["entry_eff"]
                            position["be_active"] = True

                    # Check TP targets
                    if config.exit_mode == "tp1_only":
                        tp_hit = (bar_h >= position["tp1"]) if is_long else (bar_l <= position["tp1"])
                        if tp_hit:
                            _finalize_trade(position, ts_obj, position["tp1"], "TP1 全平", position["rem_lots"])
                            position = None
                    elif config.exit_mode == "tp2_only":
                        tp_hit = (bar_h >= position["tp2"]) if is_long else (bar_l <= position["tp2"])
                        if tp_hit:
                            _finalize_trade(position, ts_obj, position["tp2"], "TP2 達標", position["rem_lots"])
                            position = None
                    else:
                        # split_tp
                        if not position["tp1_done"]:
                            tp1_hit = (bar_h >= position["tp1"]) if is_long else (bar_l <= position["tp1"])
                            if tp1_hit:
                                close_half = position["lots"] // 2
                                if close_half <= 0 or position["rem_lots"] <= 1:
                                    # Fallback when lots == 1
                                    _finalize_trade(position, ts_obj, position["tp1"], "TP1 全平", position["rem_lots"])
                                    position = None
                                else:
                                    eff_tp1 = (position["tp1"] - slip) if is_long else (position["tp1"] + slip)
                                    pts1 = (
                                        (eff_tp1 - position["entry_eff"])
                                        if is_long
                                        else (position["entry_eff"] - eff_tp1)
                                    )
                                    gross1 = pts1 * point_value * close_half
                                    fee1 = fee_per_side * close_half
                                    tax1 = eff_tp1 * point_value * close_half * tax_rate
                                    net1 = gross1 - fee1 - tax1
                                    capital += net1
                                    position["realized_net"] += net1
                                    position["tp1_cost"] += fee1 + tax1
                                    position["tp1_done"] = True
                                    position["tp1_lots"] = close_half
                                    position["tp1_eff"] = eff_tp1
                                    position["rem_lots"] -= close_half
                                    position["curr_sl"] = position["entry_eff"]
                                    position["be_active"] = True
                        else:
                            tp2_hit = (bar_h >= position["tp2"]) if is_long else (bar_l <= position["tp2"])
                            if tp2_hit:
                                _finalize_trade(position, ts_obj, position["tp2"], "TP1+TP2 達標", position["rem_lots"])
                                position = None

                # Force exit if still open at session close / max hold
                if position is not None and force_reason is not None:
                    reason = (
                        "TP1+到期平倉"
                        if position["tp1_done"] and force_reason == "到期強平"
                        else ("TP1+當沖強平" if position["tp1_done"] else force_reason)
                    )
                    _finalize_trade(position, ts_obj, bar_c, reason, position["rem_lots"])
                    position = None

                continue  # Done managing open position on this bar

            # 2) Check Entry Filters (only inside date window and allowed sessions)
            if not in_range:
                continue

            sess = get_session_type(ts_obj)
            if config.session_filter != "both" and sess != config.session_filter:
                continue

            if config.holding_mode == "day_trade" and is_near_session_end(ts_obj):
                continue

            # Update touch status for Right Confirm even if direction filter later skips
            # Only scan within current bar before choosing signal
            signal = self._evaluate_entry_signal(
                i=i,
                ts_obj=ts_obj,
                config=config,
                ptr60=ptr60,
                c60=c60,
                ema60=ema60,
                dr_mid60=dr_mid60,
                active_obs_by_tf=active_obs_by_tf,
                target_tfs=target_tfs,
                o5=o5,
                h5=h5,
                l5=l5,
                c5=c5,
            )
            if signal is None:
                continue

            is_long = signal["is_long"]
            if config.direction == "long" and not is_long:
                continue
            if config.direction == "short" and is_long:
                continue

            if config.use_daily_trend_filter:
                t_date = get_trading_date_str(ts_obj)
                if not self._check_daily_trend(t_date, is_long):
                    continue

            # Position sizing (SL / TP1 / TP2 基於訊號結構價位，滑價僅作惡化成交成本)
            raw_entry = float(signal["entry_price"])
            entry_eff = (raw_entry + slip) if is_long else (raw_entry - slip)
            sl_price = float(signal["sl_price"])
            risk_pts = abs(raw_entry - sl_price)
            if risk_pts < 4.0:
                risk_pts = 4.0
                sl_price = (raw_entry - risk_pts) if is_long else (raw_entry + risk_pts)

            risk_budget = max(capital, 0.0) * (float(config.risk_pct) / 100.0)
            risk_per_lot = risk_pts * point_value
            raw_lots = int(risk_budget // risk_per_lot) if risk_per_lot > 0 else 1

            if config.exit_mode == "split_tp":
                lots = (raw_lots // 2) * 2
                if lots < 2:
                    lots = 2 if (config.max_lots == 0 or config.max_lots >= 2) else 1
            else:
                lots = max(1, raw_lots)

            if config.max_lots > 0:
                lots = min(lots, config.max_lots)
                if config.exit_mode == "split_tp" and config.max_lots >= 2 and lots % 2 == 1:
                    lots = max(2, lots - 1)

            if lots <= 0:
                continue

            tp1 = (raw_entry + rr1 * risk_pts) if is_long else (raw_entry - rr1 * risk_pts)
            tp2 = (raw_entry + rr2 * risk_pts) if is_long else (raw_entry - rr2 * risk_pts)

            entry_fee = fee_per_side * lots
            entry_tax = entry_eff * point_value * lots * tax_rate
            entry_cost = entry_fee + entry_tax
            capital -= entry_cost

            if signal.get("ob_state") is not None:
                signal["ob_state"].used = True

            position = {
                "is_long": is_long,
                "lots": lots,
                "rem_lots": lots,
                "entry_ts": ts_obj,
                "entry_session_key": get_session_key(ts_obj),
                "entry_eff": entry_eff,
                "init_sl": sl_price,
                "curr_sl": sl_price,
                "risk_pts": risk_pts,
                "tp1": tp1,
                "tp2": tp2,
                "tp1_done": False,
                "tp1_lots": 0,
                "tp1_eff": 0.0,
                "tp1_cost": 0.0,
                "be_active": False,
                "entry_cost": entry_cost,
                "realized_net": -entry_cost,
                "signal_label": signal["signal_label"],
                "pa_type": signal["pa_type"],
                "ob_tf": signal["ob_tf"],
                "grade": signal["grade"],
                "entry_indicators": signal["entry_indicators"],
            }

        # Force close any lingering position at end of data
        if position is not None:
            last_idx = n5 - 1
            reason = "TP1+期末平倉" if position["tp1_done"] else "期末平倉"
            _finalize_trade(position, ts5_list[last_idx], float(c5[last_idx]), reason, position["rem_lots"])
            position = None
        elif equity_curve:
            _record_equity_point(ts5_list[-1])

        return self._build_summary(
            config=config,
            capital=capital,
            max_dd=max_dd,
            max_dd_pct=max_dd_pct,
            equity_curve=equity_curve,
            trades=trades,
            pa_stats=pa_stats,
            tf_stats=tf_stats,
            exit_counts=exit_counts,
        )

    def _find_touching_ob(
        self,
        active_obs_by_tf: Dict[str, List[ActiveOBState]],
        target_tfs: List[str],
        ob_type: str,
        bar_low: float,
        bar_high: float,
        bar_close: float,
        tol: float = 0.0,
    ) -> Optional[ActiveOBState]:
        for tf in target_tfs:
            for st in reversed(active_obs_by_tf.get(tf, [])):
                if st.ob.ob_type != ob_type or st.mitigated or st.used:
                    continue
                if ob_type == "BULLISH":
                    if bar_low <= st.ob.top + tol and bar_close >= st.ob.bottom - tol:
                        return st
                else:
                    if bar_high >= st.ob.bottom - tol and bar_close <= st.ob.top + tol:
                        return st
        return None

    def _evaluate_entry_signal(
        self,
        i: int,
        ts_obj: pd.Timestamp,
        config: OBRadarConfig,
        ptr60: int,
        c60: np.ndarray,
        ema60: np.ndarray,
        dr_mid60: np.ndarray,
        active_obs_by_tf: Dict[str, List[ActiveOBState]],
        target_tfs: List[str],
        o5: np.ndarray,
        h5: np.ndarray,
        l5: np.ndarray,
        c5: np.ndarray,
    ) -> Optional[Dict[str, Any]]:
        bar_o = float(o5[i])
        bar_h = float(h5[i])
        bar_l = float(l5[i])
        bar_c = float(c5[i])
        atr_val = max(float(self.atr_5k[i]), 5.0)

        # -----------------------------------------------------------------
        # Model 1: 高勝率共振 (⭐ S+/A)
        # -----------------------------------------------------------------
        if config.strategy == "resonance":
            if ptr60 < 0 or np.isnan(ema60[ptr60]) or np.isnan(dr_mid60[ptr60]):
                return None

            h_close = float(c60[ptr60])
            h_ema = float(ema60[ptr60])
            h_dr_mid = float(dr_mid60[ptr60])

            # Check Bullish Resonance
            b_pa = self.bull_pa[i]
            if config.direction in ("both", "long") and _pa_matches_filter(b_pa, config.pa_filter):
                if h_close >= h_ema:
                    in_discount = bar_c <= h_dr_mid
                    near_ob = self._find_touching_ob(
                        active_obs_by_tf, TF_PRIORITY, "BULLISH", bar_l, bar_h, bar_c, tol=0.25 * atr_val
                    )
                    if in_discount or near_ob is not None:
                        grade = "S+" if (in_discount and near_ob is not None) else "A"
                        if config.grade_filter == "S+" and grade != "S+":
                            pass
                        else:
                            sl_price = min(bar_l, float(l5[i - 1])) - config.sl_atr_mult * atr_val
                            ob_tf = near_ob.tf if near_ob else "60k"
                            return {
                                "is_long": True,
                                "entry_price": bar_c,
                                "sl_price": sl_price,
                                "pa_type": b_pa,
                                "ob_tf": ob_tf,
                                "grade": grade,
                                "signal_label": f"共振 {grade} · {b_pa}",
                                "ob_state": near_ob,
                                "entry_indicators": {
                                    "htf_sweep": f"60K EMA20 多方 + DR {'折價區' if in_discount else 'OB支撐'}",
                                    "ob_zone": f"{ob_tf.upper()} OB" if near_ob else "60K DR Discount",
                                    "ob_top": round(near_ob.ob.top, 2) if near_ob else round(h_dr_mid, 2),
                                    "ob_bottom": round(near_ob.ob.bottom, 2) if near_ob else round(bar_l, 2),
                                    "ltf_choch": f"5K {b_pa} ({grade})",
                                    "choch_price": round(bar_c, 2),
                                    "killzone": get_session_type(ts_obj).upper(),
                                },
                            }

            # Check Bearish Resonance
            s_pa = self.bear_pa[i]
            if config.direction in ("both", "short") and _pa_matches_filter(s_pa, config.pa_filter):
                if h_close <= h_ema:
                    in_premium = bar_c >= h_dr_mid
                    near_ob = self._find_touching_ob(
                        active_obs_by_tf, TF_PRIORITY, "BEARISH", bar_l, bar_h, bar_c, tol=0.25 * atr_val
                    )
                    if in_premium or near_ob is not None:
                        grade = "S+" if (in_premium and near_ob is not None) else "A"
                        if config.grade_filter == "S+" and grade != "S+":
                            pass
                        else:
                            sl_price = max(bar_h, float(h5[i - 1])) + config.sl_atr_mult * atr_val
                            ob_tf = near_ob.tf if near_ob else "60k"
                            return {
                                "is_long": False,
                                "entry_price": bar_c,
                                "sl_price": sl_price,
                                "pa_type": s_pa,
                                "ob_tf": ob_tf,
                                "grade": grade,
                                "signal_label": f"共振 {grade} · {s_pa}",
                                "ob_state": near_ob,
                                "entry_indicators": {
                                    "htf_sweep": f"60K EMA20 空方 + DR {'溢價區' if in_premium else 'OB壓力'}",
                                    "ob_zone": f"{ob_tf.upper()} OB" if near_ob else "60K DR Premium",
                                    "ob_top": round(near_ob.ob.top, 2) if near_ob else round(bar_h, 2),
                                    "ob_bottom": round(near_ob.ob.bottom, 2) if near_ob else round(h_dr_mid, 2),
                                    "ltf_choch": f"5K {s_pa} ({grade})",
                                    "choch_price": round(bar_c, 2),
                                    "killzone": get_session_type(ts_obj).upper(),
                                },
                            }
            return None

        # -----------------------------------------------------------------
        # Model 2: 左側 OB POI 掛單 (🛡️ left_poi)
        # -----------------------------------------------------------------
        if config.strategy == "left_poi":
            sl_buf = max(3.0, 0.25 * atr_val)
            for tf in target_tfs:
                for st in reversed(active_obs_by_tf.get(tf, [])):
                    if st.mitigated or st.used:
                        continue
                    mid = float(st.ob.mean_threshold)
                    if st.ob.ob_type == "BULLISH" and config.direction in ("both", "long"):
                        sl_p = float(st.ob.bottom) - sl_buf
                        # 必須是開在或高於中軸，回踩觸及中軸但未擊穿止損
                        if bar_l <= mid and bar_h >= mid and bar_l > sl_p:
                            return {
                                "is_long": True,
                                "entry_price": mid,
                                "sl_price": sl_p,
                                "pa_type": "OB POI 50%",
                                "ob_tf": tf,
                                "grade": tf.upper(),
                                "signal_label": f"左側 POI ({tf.upper()})",
                                "ob_state": st,
                                "entry_indicators": {
                                    "htf_sweep": f"{tf.upper()} Bullish OB 50% 回踩",
                                    "ob_zone": f"{tf.upper()} OB [{st.ob.bottom:.0f}-{st.ob.top:.0f}]",
                                    "ob_top": round(st.ob.top, 2),
                                    "ob_bottom": round(st.ob.bottom, 2),
                                    "ltf_choch": "Limit 掛單成交 (Mid)",
                                    "choch_price": round(mid, 2),
                                    "killzone": get_session_type(ts_obj).upper(),
                                },
                            }
                    elif st.ob.ob_type == "BEARISH" and config.direction in ("both", "short"):
                        sl_p = float(st.ob.top) + sl_buf
                        if bar_h >= mid and bar_l <= mid and bar_h < sl_p:
                            return {
                                "is_long": False,
                                "entry_price": mid,
                                "sl_price": sl_p,
                                "pa_type": "OB POI 50%",
                                "ob_tf": tf,
                                "grade": tf.upper(),
                                "signal_label": f"左側 POI ({tf.upper()})",
                                "ob_state": st,
                                "entry_indicators": {
                                    "htf_sweep": f"{tf.upper()} Bearish OB 50% 回踩",
                                    "ob_zone": f"{tf.upper()} OB [{st.ob.bottom:.0f}-{st.ob.top:.0f}]",
                                    "ob_top": round(st.ob.top, 2),
                                    "ob_bottom": round(st.ob.bottom, 2),
                                    "ltf_choch": "Limit 掛單成交 (Mid)",
                                    "choch_price": round(mid, 2),
                                    "killzone": get_session_type(ts_obj).upper(),
                                },
                            }
            return None

        # -----------------------------------------------------------------
        # Model 3: 右側 OB 突破確認 (⚡ right_confirm)
        # -----------------------------------------------------------------
        if config.strategy == "right_confirm":
            sl_buf = max(3.0, 0.25 * atr_val)
            lookback = max(1, int(config.right_confirm_lookback))
            for tf in target_tfs:
                for st in reversed(active_obs_by_tf.get(tf, [])):
                    if st.mitigated or st.used:
                        continue
                    if st.ob.ob_type == "BULLISH":
                        # 記錄觸及事件
                        if bar_l <= st.ob.top and bar_c >= st.ob.bottom - sl_buf:
                            if i - st.last_touch_idx > lookback:
                                st.touch_low = bar_l
                            else:
                                st.touch_low = min(st.touch_low, bar_l)
                            st.last_touch_idx = i

                        if (
                            config.direction in ("both", "long")
                            and 0 <= (i - st.last_touch_idx) <= lookback
                            and bar_c > st.ob.top
                            and bar_c > bar_o
                        ):
                            sl_p = min(st.touch_low, st.ob.bottom) - sl_buf
                            return {
                                "is_long": True,
                                "entry_price": bar_c,
                                "sl_price": sl_p,
                                "pa_type": "OB 突破確認",
                                "ob_tf": tf,
                                "grade": tf.upper(),
                                "signal_label": f"右側突破 ({tf.upper()})",
                                "ob_state": st,
                                "entry_indicators": {
                                    "htf_sweep": f"{tf.upper()} Bullish OB 觸及後突破",
                                    "ob_zone": f"{tf.upper()} OB [{st.ob.bottom:.0f}-{st.ob.top:.0f}]",
                                    "ob_top": round(st.ob.top, 2),
                                    "ob_bottom": round(st.ob.bottom, 2),
                                    "ltf_choch": "5K 收盤強勢站上 OB Top",
                                    "choch_price": round(st.ob.top, 2),
                                    "killzone": get_session_type(ts_obj).upper(),
                                },
                            }
                    else:
                        if bar_h >= st.ob.bottom and bar_c <= st.ob.top + sl_buf:
                            if i - st.last_touch_idx > lookback:
                                st.touch_high = bar_h
                            else:
                                st.touch_high = max(st.touch_high, bar_h)
                            st.last_touch_idx = i

                        if (
                            config.direction in ("both", "short")
                            and 0 <= (i - st.last_touch_idx) <= lookback
                            and bar_c < st.ob.bottom
                            and bar_c < bar_o
                        ):
                            sl_p = max(st.touch_high, st.ob.top) + sl_buf
                            return {
                                "is_long": False,
                                "entry_price": bar_c,
                                "sl_price": sl_p,
                                "pa_type": "OB 跌破確認",
                                "ob_tf": tf,
                                "grade": tf.upper(),
                                "signal_label": f"右側跌破 ({tf.upper()})",
                                "ob_state": st,
                                "entry_indicators": {
                                    "htf_sweep": f"{tf.upper()} Bearish OB 觸及後跌破",
                                    "ob_zone": f"{tf.upper()} OB [{st.ob.bottom:.0f}-{st.ob.top:.0f}]",
                                    "ob_top": round(st.ob.top, 2),
                                    "ob_bottom": round(st.ob.bottom, 2),
                                    "ltf_choch": "5K 收盤強勢跌破 OB Bottom",
                                    "choch_price": round(st.ob.bottom, 2),
                                    "killzone": get_session_type(ts_obj).upper(),
                                },
                            }
            return None

        return None

    def _empty_result(self, config: OBRadarConfig) -> Dict[str, Any]:
        return self._build_summary(config, config.initial_capital, 0.0, 0.0, [], [], {}, {}, {})

    def _build_summary(
        self,
        config: OBRadarConfig,
        capital: float,
        max_dd: float,
        max_dd_pct: float,
        equity_curve: List[Dict[str, Any]],
        trades: List[Dict[str, Any]],
        pa_stats: Dict[str, Dict[str, Any]],
        tf_stats: Dict[str, Dict[str, Any]],
        exit_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        init_cap = float(config.initial_capital)
        net_profit = capital - init_cap
        total_return_pct = (net_profit / init_cap * 100.0) if init_cap > 0 else 0.0
        total_trades = len(trades)
        wins = [t for t in trades if t["net_pnl"] > 0]
        losses = [t for t in trades if t["net_pnl"] <= 0]
        win_rate = (len(wins) / total_trades * 100.0) if total_trades > 0 else 0.0

        gross_wins = sum(t["net_pnl"] for t in wins)
        gross_losses = abs(sum(t["net_pnl"] for t in losses))
        profit_factor = (
            round(gross_wins / gross_losses, 2)
            if gross_losses > 0
            else (99.9 if gross_wins > 0 else 0.0)
        )
        avg_win = (gross_wins / len(wins)) if wins else 0.0
        avg_loss = (-gross_losses / len(losses)) if losses else 0.0
        expectancy = (net_profit / total_trades) if total_trades > 0 else 0.0
        total_cost = sum(t["cost"] for t in trades)
        tp1_hits = sum(1 for t in trades if t.get("tp1_hit"))
        tp2_hits = sum(1 for t in trades if t.get("tp2_hit"))
        tp1_hit_rate = (tp1_hits / total_trades * 100.0) if total_trades > 0 else 0.0
        tp2_hit_rate = (tp2_hits / total_trades * 100.0) if total_trades > 0 else 0.0

        # Annualized / Trade Sharpe approximation from per-trade return %
        if total_trades >= 2:
            rets = np.array([t["net_pnl"] / max(init_cap, 1.0) for t in trades], dtype=float)
            std_ret = float(np.std(rets, ddof=1))
            sharpe_ratio = round(float(np.mean(rets)) / std_ret * np.sqrt(total_trades), 2) if std_ret > 1e-12 else 0.0
        else:
            sharpe_ratio = 0.0

        def _format_breakdown(raw: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
            rows = []
            for name, v in raw.items():
                cnt = v["trades"]
                rows.append(
                    {
                        "name": name,
                        "trades": cnt,
                        "wins": v["wins"],
                        "win_rate": round((v["wins"] / cnt * 100.0) if cnt > 0 else 0.0, 2),
                        "tp1_hit_rate": round((v.get("tp1_hits", 0) / cnt * 100.0) if cnt > 0 else 0.0, 2),
                        "net_pnl": round(v["net_pnl"], 2),
                    }
                )
            rows.sort(key=lambda r: r["net_pnl"], reverse=True)
            return rows

        # Downsample equity curve gracefully if extremely large (> 1500 pts) while preserving extrema
        eq_out = equity_curve
        if len(equity_curve) > 1500:
            step = max(1, len(equity_curve) // 1200)
            eq_out = equity_curve[::step]
            if eq_out[-1] != equity_curve[-1]:
                eq_out.append(equity_curve[-1])

        rr1, rr2 = config.resolved_rr()
        return {
            "status": "ok",
            "config": {
                **asdict(config),
                "rr1": rr1,
                "rr2": rr2,
            },
            "metrics": {
                "total_trades": total_trades,
                "wins": len(wins),
                "losses": len(losses),
                "win_rate": round(win_rate, 2),
                "tp1_hit_rate": round(tp1_hit_rate, 2),
                "tp2_hit_rate": round(tp2_hit_rate, 2),
                "net_profit": round(net_profit, 2),
                "final_capital": round(capital, 2),
                "total_return_pct": round(total_return_pct, 2),
                "max_drawdown": round(max_dd, 2),
                "max_drawdown_pct": round(max_dd_pct, 2),
                "profit_factor": profit_factor,
                "sharpe_ratio": sharpe_ratio,
                "avg_win": round(avg_win, 2),
                "avg_loss": round(avg_loss, 2),
                "expectancy": round(expectancy, 2),
                "total_cost": round(total_cost, 2),
            },
            "equity_curve": eq_out,
            "pa_breakdown": _format_breakdown(pa_stats),
            "tf_breakdown": _format_breakdown(tf_stats),
            "exit_reasons": exit_counts,
            "trades": trades,
        }


def run_ob_radar_backtest(
    config: OBRadarConfig,
    db_path: Optional[str] = None,
    datasets: Optional[Dict[str, pd.DataFrame]] = None,
) -> Dict[str, Any]:
    """單模式回測進入點。"""
    ds = datasets or load_futures_multi_tf(
        db_path or get_default_db_path(),
        code=config.code,
        start_date=config.start_date,
        end_date=config.end_date,
    )
    engine = OBRadarBacktester(
        ds,
        swing_window=config.swing_window,
        min_fvg_points=config.min_fvg_points,
    )
    return engine.run(config)


def run_ob_radar_compare(
    base_config: OBRadarConfig,
    db_path: Optional[str] = None,
    datasets: Optional[Dict[str, pd.DataFrame]] = None,
) -> Dict[str, Any]:
    """
    三大模式一鍵對比：單一進程共用已預載的 DataFrame 與 OB 偵測快取，
    同時回測 resonance / left_poi / right_confirm 並按淨利排行。
    """
    ds = datasets or load_futures_multi_tf(
        db_path or get_default_db_path(),
        code=base_config.code,
        start_date=base_config.start_date,
        end_date=base_config.end_date,
    )
    engine = OBRadarBacktester(
        ds,
        swing_window=base_config.swing_window,
        min_fvg_points=base_config.min_fvg_points,
    )

    mode_meta = {
        "resonance": "⭐ 高勝率共振 (S+/A)",
        "left_poi": "🛡️ 左側 OB POI 掛單",
        "right_confirm": "⚡ 右側 OB 突破確認",
    }

    results_map: Dict[str, Dict[str, Any]] = {}
    leaderboard: List[Dict[str, Any]] = []

    for mode_key, label in mode_meta.items():
        cfg_dict = asdict(base_config)
        cfg_dict["strategy"] = mode_key
        # Use mode-specific default R:R unless explicitly customized meaningfully for single run
        d1, d2 = DEFAULT_RR[mode_key]
        cfg_dict["rr1"] = d1
        cfg_dict["rr2"] = d2
        mode_cfg = OBRadarConfig(**cfg_dict)

        res = engine.run(mode_cfg)
        results_map[mode_key] = res
        m = res["metrics"]
        leaderboard.append(
            {
                "strategy": mode_key,
                "label": label,
                "rr_label": f"1:{d1} / 1:{d2}",
                **m,
            }
        )

    leaderboard.sort(key=lambda r: (r["net_profit"], r["profit_factor"]), reverse=True)
    return {
        "status": "ok",
        "leaderboard": leaderboard,
        "modes": results_map,
    }
