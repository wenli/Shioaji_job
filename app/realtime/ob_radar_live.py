"""
OB 觸及即時雷達 · 即時串流與重播狀態引擎 (Zero Look-Ahead)
=============================================================
直接複用 `app.strategy.ob_radar_backtest` 與 `app.strategy.order_block` 核心邏輯，
提供三大模型同步即時監控：
1. resonance (⭐ 高勝率共振 S+/A): 60K EMA20 + 60K DR 折溢價/OB + 5K Galen Woods PA
2. left_poi (🛡️ 左側 OB POI 掛單): 監控 1D/60K/15K/5K 未緩解 OB，觸及 50% 中軸即時觸發
3. right_confirm (⚡ 右側 OB 突破確認): 近 N 根 5K 觸及未緩解 OB 後，收盤突破確認

混合精準觸發機制 (Hybrid Timing):
- 左側 POI (`left_poi`): 5K 盤中即時觸價 (觸及 OB 50% 中軸且未破止損) 即觸發正式訊號。
- 共振 (`resonance`) 與右側突破 (`right_confirm`):
  - 5K K 棒成型中：發出 `pre_alerts` (盤中預警)，不消耗 OB / 不發正式進場彈窗。
  - 5K K 棒收盤確認 (換下一根 5K 時)：評估剛收盤的 5K K 棒，發送 `confirmed_signals` (正式進場訊號)。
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

from app.strategy.ob_radar_backtest import (
    CONTRACT_SPECS,
    DEFAULT_RR,
    TF_PRIORITY,
    _pa_matches_filter,
    compute_atr,
    detect_galen_pa_arrays,
    get_session_key,
    get_session_type,
    get_trading_date_str,
    is_near_session_end,
    is_session_close_bar,
    prepare_60k_features,
    prepare_daily_trend_map,
)
from app.strategy.order_block import OrderBlock, OrderBlockConfig, OrderBlockTracker

logger = logging.getLogger(__name__)

STRATEGY_LABELS: Dict[str, str] = {
    "resonance": "⭐ 高勝率共振 (S+/A)",
    "left_poi": "🛡️ 左側 OB POI 掛單",
    "right_confirm": "⚡ 右側 OB 突破確認",
}

VALID_STRATEGIES = ("resonance", "left_poi", "right_confirm")


@dataclass
class OBRadarLiveParams:
    code: str = "TXFR1"
    primary_strategy: str = "resonance"  # "resonance" | "left_poi" | "right_confirm"
    enabled_strategies: List[str] = field(
        default_factory=lambda: ["resonance", "left_poi", "right_confirm"]
    )
    contract_type: str = "MTX"  # "MTX" | "TX"
    direction: str = "both"  # "both" | "long" | "short"
    session_filter: str = "both"  # "both" | "day" | "night"
    holding_mode: str = "day_trade"  # "day_trade" | "swing"
    max_hold_days: int = 5
    initial_capital: float = 1_000_000.0
    risk_pct: float = 1.0
    max_lots: int = 2
    slippage_ticks: float = 0.0
    exit_mode: str = "split_tp"  # "split_tp" | "tp1_only" | "tp2_only"
    rr1: Optional[float] = None
    rr2: Optional[float] = None
    breakeven_rr: float = 1.0
    use_daily_trend_filter: bool = False
    # Resonance specific
    grade_filter: str = "S+_A"  # "S+_A" | "S+"
    pa_filter: str = "all"  # "all" | "tbf_or_pin" | "tbf_only" | "pin_only"
    sl_atr_mult: float = 0.8
    # Left POI / Right Confirm specific
    monitor_tf: str = "all"  # "all" | "1d" | "60k" | "15k" | "5k"
    swing_window: int = 3
    min_fvg_points: float = 2.0
    right_confirm_lookback: int = 6

    def resolved_rr(self, strategy: str) -> Tuple[float, float]:
        d1, d2 = DEFAULT_RR.get(strategy, (1.5, 2.0))
        if strategy == self.primary_strategy:
            r1 = float(self.rr1) if self.rr1 is not None else d1
            r2 = float(self.rr2) if self.rr2 is not None else d2
        else:
            r1, r2 = d1, d2
        if r2 < r1:
            r2 = r1
        return r1, r2


def _normalize_kbar_df(df: Optional[pd.DataFrame]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"])
    out = df.copy()
    if "datetime" not in out.columns:
        if "ts" in out.columns:
            out["datetime"] = pd.to_datetime(out["ts"])
        elif isinstance(out.index, pd.DatetimeIndex):
            out["datetime"] = out.index
        else:
            return pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"])
    else:
        out["datetime"] = pd.to_datetime(out["datetime"])

    for col in ("open", "high", "low", "close", "volume"):
        if col not in out.columns:
            out[col] = 0.0
        out[col] = pd.to_numeric(out[col], errors="coerce")

    out = out.dropna(subset=["datetime", "open", "high", "low", "close"]).reset_index(drop=True)
    return out[["datetime", "open", "high", "low", "close", "volume"]]


def _query_warmup_table(
    conn: sqlite3.Connection,
    table: str,
    code: str,
    min_ts: str,
    max_ts_exclusive: str,
) -> pd.DataFrame:
    sql = (
        f"SELECT ts, open, high, low, close, volume "
        f"FROM {table} WHERE code = ? AND ts >= ? AND ts < ? ORDER BY ts ASC"
    )
    try:
        df = pd.read_sql_query(sql, conn, params=[code, min_ts, max_ts_exclusive])
    except Exception as exc:
        logger.warning(f"Warmup query failed on {table}: {exc}")
        return pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"])
    return _normalize_kbar_df(df)


def load_warmup_datasets(
    db_path: str,
    code: str,
    cutoff_ts: pd.Timestamp,
) -> Dict[str, pd.DataFrame]:
    """
    從 SQLite 載入嚴格早於 `cutoff_ts` 的多時區暖機資料：
    - 5k / 15k / 60k: [cutoff_ts - 21 天, cutoff_ts)
    - 1d: [cutoff_ts - 120 天, cutoff_date) (嚴格前一日收盤以前，零未來函數)
    """
    empty = {
        "5k": pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"]),
        "15k": pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"]),
        "60k": pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"]),
        "1d": pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"]),
    }
    if not db_path or not os.path.exists(db_path):
        return empty

    cutoff_dt = pd.Timestamp(cutoff_ts).to_pydatetime()
    min_intraday = (cutoff_dt - timedelta(days=21)).strftime("%Y-%m-%d %H:%M:%S")
    max_intraday = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
    min_1d = (cutoff_dt - timedelta(days=120)).strftime("%Y-%m-%d 00:00:00")
    max_1d = cutoff_dt.strftime("%Y-%m-%d 00:00:00")

    conn = sqlite3.connect(db_path)
    try:
        return {
            "5k": _query_warmup_table(conn, "futures5k", code, min_intraday, max_intraday),
            "15k": _query_warmup_table(conn, "futures15k", code, min_intraday, max_intraday),
            "60k": _query_warmup_table(conn, "futures60k", code, min_intraday, max_intraday),
            "1d": _query_warmup_table(conn, "futures1d", code, min_1d, max_1d),
        }
    finally:
        conn.close()


def merge_warmup_and_live(
    df_warmup: Optional[pd.DataFrame],
    df_live: Optional[pd.DataFrame],
    max_rows: int = 1200,
) -> pd.DataFrame:
    """合併歷史暖機 K 棒與即時聚合 K 棒（即時資料優先），依時間遞增排序並限制筆數。"""
    w = _normalize_kbar_df(df_warmup)
    l = _normalize_kbar_df(df_live)
    if w.empty and l.empty:
        return w
    if w.empty:
        merged = l
    elif l.empty:
        merged = w
    else:
        merged = pd.concat([w, l], ignore_index=True)
    merged = (
        merged.drop_duplicates(subset=["datetime"], keep="last")
        .sort_values("datetime")
        .reset_index(drop=True)
    )
    if max_rows > 0 and len(merged) > max_rows:
        merged = merged.iloc[-max_rows:].reset_index(drop=True)
    return merged


def _ob_key(tf: str, ob: OrderBlock) -> str:
    ts_str = pd.Timestamp(ob.formed_time).strftime("%Y-%m-%d %H:%M:%S")
    return f"{tf}|{ob.ob_type}|{ts_str}|{ob.bottom:.2f}|{ob.top:.2f}"


class OBRadarLiveEngine:
    """即時 OB 觸及雷達狀態機（重播與實盤共用）。"""

    def __init__(
        self,
        params: Optional[OBRadarLiveParams] = None,
        warmup_datasets: Optional[Dict[str, pd.DataFrame]] = None,
    ):
        self.params = params or OBRadarLiveParams()
        self.warmup: Dict[str, pd.DataFrame] = {
            tf: _normalize_kbar_df((warmup_datasets or {}).get(tf))
            for tf in ("5k", "15k", "60k", "1d")
        }

        self.last_5k_bar_ts: Optional[pd.Timestamp] = None
        self.used_ob_keys_by_strategy: Dict[str, set[str]] = {
            s: set() for s in VALID_STRATEGIES
        }
        self.emitted_signal_keys: set[str] = set()
        self.right_touch_state: Dict[str, Dict[str, Any]] = {}

        # Caches
        self._ob_detect_cache: Dict[str, Tuple[Tuple[Any, ...], List[OrderBlock]]] = {}
        self._d1_cache: Optional[Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = None
        self._1d_obs_cache: Optional[Tuple[Tuple[int, float], List[OrderBlock]]] = None
        self._refresh_1d_precompute()

    def set_warmup(self, warmup_datasets: Optional[Dict[str, pd.DataFrame]]) -> None:
        self.warmup = {
            tf: _normalize_kbar_df((warmup_datasets or {}).get(tf))
            for tf in ("5k", "15k", "60k", "1d")
        }
        self._ob_detect_cache.clear()
        self._1d_obs_cache = None
        self._refresh_1d_precompute()

    def reset_runtime_state(self) -> None:
        self.last_5k_bar_ts = None
        for s in self.used_ob_keys_by_strategy.values():
            s.clear()
        self.emitted_signal_keys.clear()
        self.right_touch_state.clear()
        self._ob_detect_cache.clear()

    def update_params(self, updates: Dict[str, Any]) -> OBRadarLiveParams:
        if not updates:
            return self.params

        old_sw = self.params.swing_window
        old_fvg = self.params.min_fvg_points

        if "primary_strategy" in updates and updates["primary_strategy"] in VALID_STRATEGIES:
            self.params.primary_strategy = str(updates["primary_strategy"])
        if "enabled_strategies" in updates and isinstance(updates["enabled_strategies"], list):
            cleaned = [s for s in updates["enabled_strategies"] if s in VALID_STRATEGIES]
            self.params.enabled_strategies = cleaned
        if "contract_type" in updates and updates["contract_type"] in CONTRACT_SPECS:
            self.params.contract_type = str(updates["contract_type"])
        if "direction" in updates and updates["direction"] in ("both", "long", "short"):
            self.params.direction = str(updates["direction"])
        if "session_filter" in updates and updates["session_filter"] in ("both", "day", "night"):
            self.params.session_filter = str(updates["session_filter"])
        if "holding_mode" in updates and updates["holding_mode"] in ("day_trade", "swing"):
            self.params.holding_mode = str(updates["holding_mode"])
        if "max_hold_days" in updates:
            self.params.max_hold_days = max(0, int(updates["max_hold_days"]))
        if "initial_capital" in updates:
            self.params.initial_capital = max(50_000.0, float(updates["initial_capital"]))
        if "risk_pct" in updates:
            self.params.risk_pct = min(10.0, max(0.1, float(updates["risk_pct"])))
        if "max_lots" in updates:
            self.params.max_lots = max(0, int(updates["max_lots"]))
        if "slippage_ticks" in updates:
            self.params.slippage_ticks = max(0.0, float(updates["slippage_ticks"]))
        if "exit_mode" in updates and updates["exit_mode"] in ("split_tp", "tp1_only", "tp2_only"):
            self.params.exit_mode = str(updates["exit_mode"])
        if "rr1" in updates:
            self.params.rr1 = float(updates["rr1"]) if updates["rr1"] not in (None, "") else None
        if "rr2" in updates:
            self.params.rr2 = float(updates["rr2"]) if updates["rr2"] not in (None, "") else None
        if "breakeven_rr" in updates:
            self.params.breakeven_rr = max(0.0, float(updates["breakeven_rr"]))
        if "use_daily_trend_filter" in updates:
            self.params.use_daily_trend_filter = bool(updates["use_daily_trend_filter"])
        if "grade_filter" in updates and updates["grade_filter"] in ("S+_A", "S+"):
            self.params.grade_filter = str(updates["grade_filter"])
        if "pa_filter" in updates and updates["pa_filter"] in ("all", "tbf_or_pin", "tbf_only", "pin_only"):
            self.params.pa_filter = str(updates["pa_filter"])
        if "sl_atr_mult" in updates:
            self.params.sl_atr_mult = min(3.0, max(0.1, float(updates["sl_atr_mult"])))
        if "monitor_tf" in updates and updates["monitor_tf"] in ("all", "1d", "60k", "15k", "5k"):
            self.params.monitor_tf = str(updates["monitor_tf"])
        if "swing_window" in updates:
            self.params.swing_window = min(10, max(2, int(updates["swing_window"])))
        if "min_fvg_points" in updates:
            self.params.min_fvg_points = max(0.0, float(updates["min_fvg_points"]))
        if "right_confirm_lookback" in updates:
            self.params.right_confirm_lookback = min(20, max(1, int(updates["right_confirm_lookback"])))

        if self.params.swing_window != old_sw or self.params.min_fvg_points != old_fvg:
            self._ob_detect_cache.clear()
            self._1d_obs_cache = None

        return self.params

    def _refresh_1d_precompute(self) -> None:
        df_1d = self.warmup.get("1d", pd.DataFrame())
        self._d1_cache = prepare_daily_trend_map(df_1d)

    def _get_1d_trend_snapshot(self, bar_date_str: str) -> Dict[str, Any]:
        dates, closes, ma20s, ma60s = self._d1_cache or (np.array([]), np.array([]), np.array([]), np.array([]))
        if len(dates) == 0:
            return {
                "date": None,
                "close": None,
                "ma20": None,
                "ma60": None,
                "bias": "NEUTRAL",
                "filter_enabled": self.params.use_daily_trend_filter,
            }
        idx = int(np.searchsorted(dates, bar_date_str, side="left")) - 1
        if idx < 0:
            return {
                "date": None,
                "close": None,
                "ma20": None,
                "ma60": None,
                "bias": "NEUTRAL",
                "filter_enabled": self.params.use_daily_trend_filter,
            }
        cl = float(closes[idx])
        m20 = None if np.isnan(ma20s[idx]) else float(ma20s[idx])
        m60 = None if np.isnan(ma60s[idx]) else float(ma60s[idx])
        bias = "NEUTRAL"
        if m20 is not None and m60 is not None:
            if cl >= m20 and m20 >= m60:
                bias = "BULL"
            elif cl <= m20 and m20 <= m60:
                bias = "BEAR"
        return {
            "date": str(dates[idx]),
            "close": round(cl, 2),
            "ma20": round(m20, 2) if m20 is not None else None,
            "ma60": round(m60, 2) if m60 is not None else None,
            "bias": bias,
            "filter_enabled": self.params.use_daily_trend_filter,
        }

    def _detect_obs_cached(self, tf: str, df_tf: pd.DataFrame) -> List[OrderBlock]:
        sw = int(self.params.swing_window)
        min_fvg = float(self.params.min_fvg_points)
        if df_tf is None or len(df_tf) < max(8, sw * 2 + 3):
            return []

        if tf == "1d":
            if self._1d_obs_cache is not None and self._1d_obs_cache[0] == (sw, min_fvg):
                return self._1d_obs_cache[1]
            ob_cfg = OrderBlockConfig(
                contract_type=self.params.contract_type,
                swing_window=sw,
                require_fvg=True,
                min_fvg_points=min_fvg,
                ob_zone_mode="candle",
            )
            _, obs = OrderBlockTracker.detect_5k_order_blocks(df_tf, ob_cfg)
            self._1d_obs_cache = ((sw, min_fvg), obs)
            return obs

        last_ts = int(pd.Timestamp(df_tf["datetime"].iloc[-1]).value)
        prev_ts = int(pd.Timestamp(df_tf["datetime"].iloc[-2]).value) if len(df_tf) >= 2 else 0
        # Key excludes intra-bar price fluctuations once bar count & timestamps are unchanged;
        # Wait: on current forming bar, high/low/close can trigger a new BOS before close, so include last close/high/low rounded or only detect on closed bars.
        # Actually detect_5k_order_blocks on <=1200 bars takes ~2-4ms; including last bar close/high/low ensures forming BOS is cached per unique tick.
        last_row = df_tf.iloc[-1]
        cache_key = (
            len(df_tf),
            last_ts,
            prev_ts,
            round(float(last_row["high"]), 2),
            round(float(last_row["low"]), 2),
            round(float(last_row["close"]), 2),
            sw,
            min_fvg,
        )
        cached = self._ob_detect_cache.get(tf)
        if cached is not None and cached[0] == cache_key:
            return cached[1]

        ob_cfg = OrderBlockConfig(
            contract_type=self.params.contract_type,
            swing_window=sw,
            require_fvg=True,
            min_fvg_points=min_fvg,
            ob_zone_mode="candle",
        )
        _, obs = OrderBlockTracker.detect_5k_order_blocks(df_tf, ob_cfg)
        self._ob_detect_cache[tf] = (cache_key, obs)
        return obs

    def _collect_active_obs(
        self,
        obs_by_tf: Dict[str, List[OrderBlock]],
        df_5k: pd.DataFrame,
        cutoff_ts: pd.Timestamp,
    ) -> Dict[str, List[Tuple[str, OrderBlock]]]:
        """
        依據已收盤 5K 棒篩選未緩解 (unmitigated) OB。
        只考量 formed_time <= cutoff_ts 的 OB，並用 formed_time 之後的已收盤 5K 棒驗證是否已被貫穿緩解。
        """
        if df_5k.empty:
            return {tf: [] for tf in TF_PRIORITY}

        # Closed 5k bars strictly before the current forming bar (or <= cutoff_ts)
        ts_5k = df_5k["datetime"].to_numpy()
        c_5k = df_5k["close"].to_numpy(dtype=float)
        cutoff_np = np.datetime64(pd.Timestamp(cutoff_ts))

        active_by_tf: Dict[str, List[Tuple[str, OrderBlock]]] = {}
        for tf in TF_PRIORITY:
            kept: List[Tuple[str, OrderBlock]] = []
            for ob in obs_by_tf.get(tf, []):
                formed_ts = pd.Timestamp(ob.formed_time)
                if formed_ts > cutoff_ts:
                    continue
                formed_np = np.datetime64(formed_ts)
                # Check if any closed 5K bar strictly after OB formation mitigated it
                mask = (ts_5k > formed_np) & (ts_5k <= cutoff_np)
                if np.any(mask):
                    sub_closes = c_5k[mask]
                    if ob.ob_type == "BULLISH" and np.any(sub_closes < ob.bottom):
                        continue
                    if ob.ob_type == "BEARISH" and np.any(sub_closes > ob.top):
                        continue
                k = _ob_key(tf, ob)
                kept.append((k, ob))
            active_by_tf[tf] = kept[-20:]
        return active_by_tf

    def _build_signal_plan(
        self,
        strategy: str,
        is_long: bool,
        entry_price: float,
        sl_price: float,
        signal_label: str,
        grade: str,
        pa_type: str,
        ob_tf: str,
        ob_zone: str,
        bar_time: str,
        timing: str,
        ob_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        spec = CONTRACT_SPECS.get(self.params.contract_type, CONTRACT_SPECS["MTX"])
        point_value = float(spec["point_value"])
        rr1, rr2 = self.params.resolved_rr(strategy)

        raw_entry = float(entry_price)
        raw_sl = float(sl_price)
        risk_pts = abs(raw_entry - raw_sl)
        if risk_pts < 4.0:
            risk_pts = 4.0
            raw_sl = (raw_entry - risk_pts) if is_long else (raw_entry + risk_pts)

        risk_budget = max(float(self.params.initial_capital), 0.0) * (float(self.params.risk_pct) / 100.0)
        risk_per_lot = risk_pts * point_value
        raw_lots = int(risk_budget // risk_per_lot) if risk_per_lot > 0 else 1

        if self.params.exit_mode == "split_tp":
            lots = (raw_lots // 2) * 2
            if lots < 2:
                lots = 2 if (self.params.max_lots == 0 or self.params.max_lots >= 2) else 1
        else:
            lots = max(1, raw_lots)

        if self.params.max_lots > 0:
            lots = min(lots, self.params.max_lots)
            if self.params.exit_mode == "split_tp" and self.params.max_lots >= 2 and lots % 2 == 1:
                lots = max(2, lots - 1)

        tp1 = (raw_entry + rr1 * risk_pts) if is_long else (raw_entry - rr1 * risk_pts)
        tp2 = (raw_entry + rr2 * risk_pts) if is_long else (raw_entry - rr2 * risk_pts)
        risk_ntd = round(risk_pts * point_value * lots, 0)

        return {
            "strategy": strategy,
            "strategy_label": STRATEGY_LABELS.get(strategy, strategy),
            "is_primary": strategy == self.params.primary_strategy,
            "direction": "Long" if is_long else "Short",
            "is_long": is_long,
            "signal_label": signal_label,
            "grade": grade,
            "pa_type": pa_type,
            "ob_tf": ob_tf,
            "ob_zone": ob_zone,
            "bar_time": bar_time,
            "entry_price": round(raw_entry, 2),
            "sl_price": round(raw_sl, 2),
            "tp1": round(tp1, 2),
            "tp2": round(tp2, 2),
            "risk_pts": round(risk_pts, 2),
            "rr1": rr1,
            "rr2": rr2,
            "lots": lots,
            "risk_ntd": risk_ntd,
            "contract_type": self.params.contract_type,
            "exit_mode": self.params.exit_mode,
            "timing": timing,
            "ob_key": ob_key,
        }

    def _passes_common_filters(self, ts_obj: pd.Timestamp, is_long: bool, d1_bias: str) -> bool:
        sess = get_session_type(ts_obj)
        if self.params.session_filter != "both" and sess != self.params.session_filter:
            return False
        if self.params.holding_mode == "day_trade" and is_near_session_end(ts_obj):
            return False
        if self.params.direction == "long" and not is_long:
            return False
        if self.params.direction == "short" and is_long:
            return False
        if self.params.use_daily_trend_filter:
            if is_long and d1_bias != "BULL":
                return False
            if (not is_long) and d1_bias != "BEAR":
                return False
        return True

    def _find_touching_ob(
        self,
        active_by_tf: Dict[str, List[Tuple[str, OrderBlock]]],
        target_tfs: List[str],
        ob_type: str,
        bar_low: float,
        bar_high: float,
        bar_close: float,
        tol: float = 0.0,
        used_keys: Optional[set[str]] = None,
    ) -> Optional[Tuple[str, str, OrderBlock]]:
        used_set = used_keys if used_keys is not None else set()
        for tf in target_tfs:
            for k, ob in reversed(active_by_tf.get(tf, [])):
                if ob.ob_type != ob_type or k in used_set:
                    continue
                if ob_type == "BULLISH":
                    if bar_low <= ob.top + tol and bar_close >= ob.bottom - tol:
                        return tf, k, ob
                else:
                    if bar_high >= ob.bottom - tol and bar_close <= ob.top + tol:
                        return tf, k, ob
        return None

    def _eval_resonance_at_idx(
        self,
        idx: int,
        df_5k: pd.DataFrame,
        bull_pa: List[Optional[str]],
        bear_pa: List[Optional[str]],
        atr_5k: np.ndarray,
        df_60k_feat: pd.DataFrame,
        active_by_tf: Dict[str, List[Tuple[str, OrderBlock]]],
        d1_bias: str,
        timing: str,
    ) -> List[Dict[str, Any]]:
        if idx < 1 or df_60k_feat.empty:
            return []
        ts_obj = pd.Timestamp(df_5k["datetime"].iloc[idx])
        bar_h = float(df_5k["high"].iloc[idx])
        bar_l = float(df_5k["low"].iloc[idx])
        bar_c = float(df_5k["close"].iloc[idx])
        prev_h = float(df_5k["high"].iloc[idx - 1])
        prev_l = float(df_5k["low"].iloc[idx - 1])
        atr_val = max(float(atr_5k[idx]), 5.0)

        # Latest 60k bar <= ts_obj
        sub_60 = df_60k_feat[df_60k_feat["datetime"] <= ts_obj]
        if sub_60.empty:
            return []
        last60 = sub_60.iloc[-1]
        if pd.isna(last60["ema20"]) or pd.isna(last60["dr_mid"]):
            return []
        h_close = float(last60["close"])
        h_ema = float(last60["ema20"])
        h_dr_mid = float(last60["dr_mid"])

        results: List[Dict[str, Any]] = []
        bar_time_str = ts_obj.strftime("%Y-%m-%d %H:%M:%S")

        # Bullish resonance
        b_pa = bull_pa[idx]
        if _pa_matches_filter(b_pa, self.params.pa_filter) and h_close >= h_ema:
            if self._passes_common_filters(ts_obj, True, d1_bias):
                in_discount = bar_c <= h_dr_mid
                near_ob = self._find_touching_ob(
                    active_by_tf, TF_PRIORITY, "BULLISH", bar_l, bar_h, bar_c, tol=0.25 * atr_val,
                    used_keys=self.used_ob_keys_by_strategy["resonance"],
                )
                if in_discount or near_ob is not None:
                    grade = "S+" if (in_discount and near_ob is not None) else "A"
                    if not (self.params.grade_filter == "S+" and grade != "S+"):
                        sl_p = min(bar_l, prev_l) - self.params.sl_atr_mult * atr_val
                        ob_tf = near_ob[0] if near_ob else "60k"
                        ob_key = near_ob[1] if near_ob else None
                        ob_zone = (
                            f"{ob_tf.upper()} OB [{near_ob[2].bottom:.0f}-{near_ob[2].top:.0f}]"
                            if near_ob
                            else "60K DR 折價區"
                        )
                        results.append(
                            self._build_signal_plan(
                                strategy="resonance",
                                is_long=True,
                                entry_price=bar_c,
                                sl_price=sl_p,
                                signal_label=f"共振 {grade} · {b_pa}",
                                grade=grade,
                                pa_type=b_pa or "",
                                ob_tf=ob_tf,
                                ob_zone=ob_zone,
                                bar_time=bar_time_str,
                                timing=timing,
                                ob_key=ob_key,
                            )
                        )

        # Bearish resonance
        s_pa = bear_pa[idx]
        if _pa_matches_filter(s_pa, self.params.pa_filter) and h_close <= h_ema:
            if self._passes_common_filters(ts_obj, False, d1_bias):
                in_premium = bar_c >= h_dr_mid
                near_ob = self._find_touching_ob(
                    active_by_tf, TF_PRIORITY, "BEARISH", bar_l, bar_h, bar_c, tol=0.25 * atr_val,
                    used_keys=self.used_ob_keys_by_strategy["resonance"],
                )
                if in_premium or near_ob is not None:
                    grade = "S+" if (in_premium and near_ob is not None) else "A"
                    if not (self.params.grade_filter == "S+" and grade != "S+"):
                        sl_p = max(bar_h, prev_h) + self.params.sl_atr_mult * atr_val
                        ob_tf = near_ob[0] if near_ob else "60k"
                        ob_key = near_ob[1] if near_ob else None
                        ob_zone = (
                            f"{ob_tf.upper()} OB [{near_ob[2].bottom:.0f}-{near_ob[2].top:.0f}]"
                            if near_ob
                            else "60K DR 溢價區"
                        )
                        results.append(
                            self._build_signal_plan(
                                strategy="resonance",
                                is_long=False,
                                entry_price=bar_c,
                                sl_price=sl_p,
                                signal_label=f"共振 {grade} · {s_pa}",
                                grade=grade,
                                pa_type=s_pa or "",
                                ob_tf=ob_tf,
                                ob_zone=ob_zone,
                                bar_time=bar_time_str,
                                timing=timing,
                                ob_key=ob_key,
                            )
                        )
        return results

    def _eval_left_poi_at_idx(
        self,
        idx: int,
        df_5k: pd.DataFrame,
        atr_5k: np.ndarray,
        active_by_tf: Dict[str, List[Tuple[str, OrderBlock]]],
        d1_bias: str,
        current_price: float,
    ) -> List[Dict[str, Any]]:
        if idx < 0:
            return []
        ts_obj = pd.Timestamp(df_5k["datetime"].iloc[idx])
        bar_h = max(float(df_5k["high"].iloc[idx]), current_price)
        bar_l = min(float(df_5k["low"].iloc[idx]), current_price)
        atr_val = max(float(atr_5k[idx]), 5.0)
        sl_buf = max(3.0, 0.25 * atr_val)
        target_tfs = TF_PRIORITY if self.params.monitor_tf == "all" else [self.params.monitor_tf]
        bar_time_str = ts_obj.strftime("%Y-%m-%d %H:%M:%S")

        results: List[Dict[str, Any]] = []
        used_left = self.used_ob_keys_by_strategy["left_poi"]
        for tf in target_tfs:
            for k, ob in reversed(active_by_tf.get(tf, [])):
                if k in used_left:
                    continue
                mid = float(ob.mean_threshold)
                if ob.ob_type == "BULLISH":
                    if not self._passes_common_filters(ts_obj, True, d1_bias):
                        continue
                    sl_p = float(ob.bottom) - sl_buf
                    if bar_l <= mid <= bar_h and bar_l > sl_p:
                        results.append(
                            self._build_signal_plan(
                                strategy="left_poi",
                                is_long=True,
                                entry_price=mid,
                                sl_price=sl_p,
                                signal_label=f"左側 POI ({tf.upper()})",
                                grade=tf.upper(),
                                pa_type="OB POI 50%",
                                ob_tf=tf,
                                ob_zone=f"{tf.upper()} OB [{ob.bottom:.0f}-{ob.top:.0f}]",
                                bar_time=bar_time_str,
                                timing="realtime_touch",
                                ob_key=k,
                            )
                        )
                        return results  # one at a time cleanly
                else:
                    if not self._passes_common_filters(ts_obj, False, d1_bias):
                        continue
                    sl_p = float(ob.top) + sl_buf
                    if bar_l <= mid <= bar_h and bar_h < sl_p:
                        results.append(
                            self._build_signal_plan(
                                strategy="left_poi",
                                is_long=False,
                                entry_price=mid,
                                sl_price=sl_p,
                                signal_label=f"左側 POI ({tf.upper()})",
                                grade=tf.upper(),
                                pa_type="OB POI 50%",
                                ob_tf=tf,
                                ob_zone=f"{tf.upper()} OB [{ob.bottom:.0f}-{ob.top:.0f}]",
                                bar_time=bar_time_str,
                                timing="realtime_touch",
                                ob_key=k,
                            )
                        )
                        return results
        return results

    def _update_right_touch_and_eval(
        self,
        idx: int,
        df_5k: pd.DataFrame,
        atr_5k: np.ndarray,
        active_by_tf: Dict[str, List[Tuple[str, OrderBlock]]],
        d1_bias: str,
        timing: str,
        mutate_touch_state: bool,
    ) -> List[Dict[str, Any]]:
        if idx < 0:
            return []
        ts_obj = pd.Timestamp(df_5k["datetime"].iloc[idx])
        bar_o = float(df_5k["open"].iloc[idx])
        bar_h = float(df_5k["high"].iloc[idx])
        bar_l = float(df_5k["low"].iloc[idx])
        bar_c = float(df_5k["close"].iloc[idx])
        atr_val = max(float(atr_5k[idx]), 5.0)
        sl_buf = max(3.0, 0.25 * atr_val)
        lookback = max(1, int(self.params.right_confirm_lookback))
        target_tfs = TF_PRIORITY if self.params.monitor_tf == "all" else [self.params.monitor_tf]
        bar_time_str = ts_obj.strftime("%Y-%m-%d %H:%M:%S")

        results: List[Dict[str, Any]] = []
        used_right = self.used_ob_keys_by_strategy["right_confirm"]
        for tf in target_tfs:
            for k, ob in reversed(active_by_tf.get(tf, [])):
                if k in used_right:
                    continue
                st = self.right_touch_state.get(k)
                if ob.ob_type == "BULLISH":
                    touched_now = bar_l <= ob.top and bar_c >= ob.bottom - sl_buf
                    eff_touch_idx = st["last_touch_idx"] if st else -1000
                    eff_touch_low = st["touch_low"] if st else bar_l
                    if touched_now:
                        if idx - eff_touch_idx > lookback:
                            eff_touch_low = bar_l
                        else:
                            eff_touch_low = min(eff_touch_low, bar_l)
                        eff_touch_idx = idx
                        if mutate_touch_state:
                            self.right_touch_state[k] = {
                                "last_touch_idx": eff_touch_idx,
                                "touch_low": eff_touch_low,
                                "touch_high": 0.0,
                            }
                    if (
                        0 <= (idx - eff_touch_idx) <= lookback
                        and bar_c > ob.top
                        and bar_c > bar_o
                        and self._passes_common_filters(ts_obj, True, d1_bias)
                    ):
                        sl_p = min(eff_touch_low, ob.bottom) - sl_buf
                        results.append(
                            self._build_signal_plan(
                                strategy="right_confirm",
                                is_long=True,
                                entry_price=bar_c,
                                sl_price=sl_p,
                                signal_label=f"右側突破 ({tf.upper()})",
                                grade=tf.upper(),
                                pa_type="OB 突破確認",
                                ob_tf=tf,
                                ob_zone=f"{tf.upper()} OB [{ob.bottom:.0f}-{ob.top:.0f}]",
                                bar_time=bar_time_str,
                                timing=timing,
                                ob_key=k,
                            )
                        )
                        return results
                else:
                    touched_now = bar_h >= ob.bottom and bar_c <= ob.top + sl_buf
                    eff_touch_idx = st["last_touch_idx"] if st else -1000
                    eff_touch_high = st["touch_high"] if st else bar_h
                    if touched_now:
                        if idx - eff_touch_idx > lookback:
                            eff_touch_high = bar_h
                        else:
                            eff_touch_high = max(eff_touch_high, bar_h)
                        eff_touch_idx = idx
                        if mutate_touch_state:
                            self.right_touch_state[k] = {
                                "last_touch_idx": eff_touch_idx,
                                "touch_low": 0.0,
                                "touch_high": eff_touch_high,
                            }
                    if (
                        0 <= (idx - eff_touch_idx) <= lookback
                        and bar_c < ob.bottom
                        and bar_c < bar_o
                        and self._passes_common_filters(ts_obj, False, d1_bias)
                    ):
                        sl_p = max(eff_touch_high, ob.top) + sl_buf
                        results.append(
                            self._build_signal_plan(
                                strategy="right_confirm",
                                is_long=False,
                                entry_price=bar_c,
                                sl_price=sl_p,
                                signal_label=f"右側跌破 ({tf.upper()})",
                                grade=tf.upper(),
                                pa_type="OB 跌破確認",
                                ob_tf=tf,
                                ob_zone=f"{tf.upper()} OB [{ob.bottom:.0f}-{ob.top:.0f}]",
                                bar_time=bar_time_str,
                                timing=timing,
                                ob_key=k,
                            )
                        )
                        return results
        return results

    def _seed_right_touch_history(
        self,
        df_5k: pd.DataFrame,
        atr_5k: np.ndarray,
        active_by_tf: Dict[str, List[Tuple[str, OrderBlock]]],
        end_idx_exclusive: int,
    ) -> None:
        """預先掃描最近 `right_confirm_lookback` 根已收盤 5K 棒對活躍 OB 的觸及記錄。"""
        if df_5k.empty or end_idx_exclusive <= 0:
            return
        lookback = max(1, int(self.params.right_confirm_lookback))
        start_idx = max(0, end_idx_exclusive - lookback - 1)
        h_arr = df_5k["high"].to_numpy(dtype=float)
        l_arr = df_5k["low"].to_numpy(dtype=float)
        c_arr = df_5k["close"].to_numpy(dtype=float)

        for idx in range(start_idx, end_idx_exclusive):
            atr_val = max(float(atr_5k[idx]), 5.0)
            sl_buf = max(3.0, 0.25 * atr_val)
            for tf in TF_PRIORITY:
                for k, ob in active_by_tf.get(tf, []):
                    if ob.ob_type == "BULLISH":
                        if l_arr[idx] <= ob.top and c_arr[idx] >= ob.bottom - sl_buf:
                            st = self.right_touch_state.get(k)
                            if st is None or (idx - st["last_touch_idx"] > lookback):
                                self.right_touch_state[k] = {
                                    "last_touch_idx": idx,
                                    "touch_low": float(l_arr[idx]),
                                    "touch_high": 0.0,
                                }
                            else:
                                st["last_touch_idx"] = idx
                                st["touch_low"] = min(st["touch_low"], float(l_arr[idx]))
                    else:
                        if h_arr[idx] >= ob.bottom and c_arr[idx] <= ob.top + sl_buf:
                            st = self.right_touch_state.get(k)
                            if st is None or (idx - st["last_touch_idx"] > lookback):
                                self.right_touch_state[k] = {
                                    "last_touch_idx": idx,
                                    "touch_low": 0.0,
                                    "touch_high": float(h_arr[idx]),
                                }
                            else:
                                st["last_touch_idx"] = idx
                                st["touch_high"] = max(st["touch_high"], float(h_arr[idx]))

    def _build_pa_marker(self, ts_obj: pd.Timestamp, pa_name: str, is_long: bool) -> Dict[str, Any]:
        return {
            "time_str": ts_obj.strftime("%Y-%m-%d %H:%M:%S"),
            "pa": pa_name,
            "is_long": is_long,
            "position": "belowBar" if is_long else "aboveBar",
            "color": "#22d3ee" if is_long else "#f43f5e",
            "shape": "arrowUp" if is_long else "arrowDown",
            "text": pa_name,
        }

    def evaluate(
        self,
        df_5k_live: Optional[pd.DataFrame],
        df_15k_live: Optional[pd.DataFrame],
        df_60k_live: Optional[pd.DataFrame],
        current_price: float,
        current_ts: Any,
        is_history_init: bool = False,
        pdh: Optional[float] = None,
        pdl: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts_now = pd.Timestamp(current_ts)
        df_5k = merge_warmup_and_live(self.warmup.get("5k"), df_5k_live, max_rows=1200)
        df_15k = merge_warmup_and_live(self.warmup.get("15k"), df_15k_live, max_rows=600)
        df_60k = merge_warmup_and_live(self.warmup.get("60k"), df_60k_live, max_rows=300)

        t_date_str = get_trading_date_str(ts_now)
        d1_trend = self._get_1d_trend_snapshot(t_date_str)
        d1_bias = d1_trend["bias"]

        df_60k_feat = prepare_60k_features(df_60k)
        tf60_snapshot: Dict[str, Any] = {
            "close": None,
            "ema20": None,
            "bias": "NEUTRAL",
            "dr_high": None,
            "dr_mid": None,
            "dr_low": None,
            "zone": "NEUTRAL",
        }
        ema20_series_60k: List[Dict[str, Any]] = []
        if not df_60k_feat.empty:
            last60 = df_60k_feat.iloc[-1]
            c60 = float(last60["close"])
            e60 = None if pd.isna(last60["ema20"]) else float(last60["ema20"])
            dr_h = None if pd.isna(last60["dr_high"]) else float(last60["dr_high"])
            dr_m = None if pd.isna(last60["dr_mid"]) else float(last60["dr_mid"])
            dr_l = None if pd.isna(last60["dr_low"]) else float(last60["dr_low"])
            bias60 = "NEUTRAL"
            if e60 is not None:
                bias60 = "BULL" if c60 >= e60 else "BEAR"
            zone60 = "NEUTRAL"
            if dr_m is not None:
                zone60 = "DISCOUNT" if current_price <= dr_m else "PREMIUM"
            tf60_snapshot = {
                "close": round(c60, 2),
                "ema20": round(e60, 2) if e60 is not None else None,
                "bias": bias60,
                "dr_high": round(dr_h, 2) if dr_h is not None else None,
                "dr_mid": round(dr_m, 2) if dr_m is not None else None,
                "dr_low": round(dr_l, 2) if dr_l is not None else None,
                "zone": zone60,
            }
            if is_history_init:
                for _, r in df_60k_feat.iterrows():
                    if not pd.isna(r["ema20"]):
                        ema20_series_60k.append(
                            {
                                "time": pd.Timestamp(r["datetime"]).strftime("%Y-%m-%d %H:%M:%S"),
                                "value": round(float(r["ema20"]), 2),
                            }
                        )
            else:
                if e60 is not None:
                    ema20_series_60k.append(
                        {
                            "time": pd.Timestamp(last60["datetime"]).strftime("%Y-%m-%d %H:%M:%S"),
                            "value": round(e60, 2),
                        }
                    )

        if df_5k.empty:
            return {
                "params": asdict(self.params),
                "session": get_session_type(ts_now),
                "is_session_close": is_session_close_bar(ts_now),
                "d1_trend": d1_trend,
                "tf60": tf60_snapshot,
                "ema20_series_60k": ema20_series_60k,
                "pa_markers_5k": [],
                "active_obs": [],
                "pre_alerts": [],
                "confirmed_signals": [],
                "pdh": pdh,
                "pdl": pdl,
            }

        atr_5k = compute_atr(df_5k, 14)
        bull_pa, bear_pa = detect_galen_pa_arrays(df_5k, atr_5k)

        obs_by_tf = {
            "1d": self._detect_obs_cached("1d", self.warmup.get("1d", pd.DataFrame())),
            "60k": self._detect_obs_cached("60k", df_60k),
            "15k": self._detect_obs_cached("15k", df_15k),
            "5k": self._detect_obs_cached("5k", df_5k),
        }

        latest_5k_ts = pd.Timestamp(df_5k["datetime"].iloc[-1])
        # For mitigation & OB availability, strictly consider closed bars (< latest_5k_ts)
        # while allowing newly formed higher-TF OBs up to latest_5k_ts
        closed_cutoff_ts = (
            pd.Timestamp(df_5k["datetime"].iloc[-2]) if len(df_5k) >= 2 else latest_5k_ts
        )
        active_by_tf = self._collect_active_obs(obs_by_tf, df_5k, closed_cutoff_ts)

        pre_alerts: List[Dict[str, Any]] = []
        confirmed_signals: List[Dict[str, Any]] = []
        pa_markers_5k: List[Dict[str, Any]] = []

        enabled_set = set(self.params.enabled_strategies)

        if is_history_init:
            self.last_5k_bar_ts = latest_5k_ts
            self._seed_right_touch_history(df_5k, atr_5k, active_by_tf, len(df_5k) - 1)
            start_m = max(1, len(df_5k) - 200)
            for idx in range(start_m, len(df_5k) - 1):
                t_i = pd.Timestamp(df_5k["datetime"].iloc[idx])
                if bull_pa[idx]:
                    pa_markers_5k.append(self._build_pa_marker(t_i, bull_pa[idx], True))
                if bear_pa[idx]:
                    pa_markers_5k.append(self._build_pa_marker(t_i, bear_pa[idx], False))
        else:
            # 1) Did a 5K bar just close?
            bar_closed = (
                self.last_5k_bar_ts is not None
                and latest_5k_ts > self.last_5k_bar_ts
                and len(df_5k) >= 2
            )
            if bar_closed:
                closed_idx = len(df_5k) - 2
                closed_ts = pd.Timestamp(df_5k["datetime"].iloc[closed_idx])
                if bull_pa[closed_idx]:
                    pa_markers_5k.append(self._build_pa_marker(closed_ts, bull_pa[closed_idx], True))
                if bear_pa[closed_idx]:
                    pa_markers_5k.append(self._build_pa_marker(closed_ts, bear_pa[closed_idx], False))

                if "resonance" in enabled_set:
                    for sig in self._eval_resonance_at_idx(
                        closed_idx,
                        df_5k,
                        bull_pa,
                        bear_pa,
                        atr_5k,
                        df_60k_feat,
                        active_by_tf,
                        d1_bias,
                        timing="bar_close",
                    ):
                        sig_key = f"{sig['strategy']}|{sig['bar_time']}|{sig['direction']}"
                        if sig_key not in self.emitted_signal_keys:
                            self.emitted_signal_keys.add(sig_key)
                            if sig.get("ob_key"):
                                self.used_ob_keys_by_strategy["resonance"].add(sig["ob_key"])
                            confirmed_signals.append(sig)

                if "right_confirm" in enabled_set:
                    for sig in self._update_right_touch_and_eval(
                        closed_idx,
                        df_5k,
                        atr_5k,
                        active_by_tf,
                        d1_bias,
                        timing="bar_close",
                        mutate_touch_state=True,
                    ):
                        sig_key = f"{sig['strategy']}|{sig['bar_time']}|{sig['direction']}"
                        if sig_key not in self.emitted_signal_keys:
                            self.emitted_signal_keys.add(sig_key)
                            if sig.get("ob_key"):
                                self.used_ob_keys_by_strategy["right_confirm"].add(sig["ob_key"])
                            confirmed_signals.append(sig)
                else:
                    # Keep touch state updated in case user toggles right_confirm on mid-session
                    self._update_right_touch_and_eval(
                        closed_idx,
                        df_5k,
                        atr_5k,
                        active_by_tf,
                        d1_bias,
                        timing="bar_close",
                        mutate_touch_state=True,
                    )
            elif self.last_5k_bar_ts is None:
                self._seed_right_touch_history(df_5k, atr_5k, active_by_tf, len(df_5k) - 1)

            self.last_5k_bar_ts = latest_5k_ts
            cur_idx = len(df_5k) - 1

            # 2) Intra-bar Left POI immediate touch
            if "left_poi" in enabled_set:
                for sig in self._eval_left_poi_at_idx(
                    cur_idx, df_5k, atr_5k, active_by_tf, d1_bias, float(current_price)
                ):
                    sig_key = f"{sig['strategy']}|{sig.get('ob_key') or sig['bar_time']}|{sig['direction']}"
                    if sig_key not in self.emitted_signal_keys:
                        self.emitted_signal_keys.add(sig_key)
                        if sig.get("ob_key"):
                            self.used_ob_keys_by_strategy["left_poi"].add(sig["ob_key"])
                        confirmed_signals.append(sig)

            # 3) Intra-bar forming 5K Pre-alerts for Resonance & Right Confirm
            if "resonance" in enabled_set:
                pre_alerts.extend(
                    self._eval_resonance_at_idx(
                        cur_idx,
                        df_5k,
                        bull_pa,
                        bear_pa,
                        atr_5k,
                        df_60k_feat,
                        active_by_tf,
                        d1_bias,
                        timing="forming_5k",
                    )
                )
            if "right_confirm" in enabled_set:
                pre_alerts.extend(
                    self._update_right_touch_and_eval(
                        cur_idx,
                        df_5k,
                        atr_5k,
                        active_by_tf,
                        d1_bias,
                        timing="forming_5k",
                        mutate_touch_state=False,
                    )
                )

        # Build UI list of active OBs sorted by TF priority then proximity to current_price
        cur_low = float(df_5k["low"].iloc[-1])
        cur_high = float(df_5k["high"].iloc[-1])
        active_obs_list: List[Dict[str, Any]] = []
        for tf in TF_PRIORITY:
            for k, ob in active_by_tf.get(tf, []):
                is_used = any(k in s for s in self.used_ob_keys_by_strategy.values())
                touching = (cur_low <= ob.top and cur_high >= ob.bottom)
                if current_price > ob.top:
                    dist_pts = current_price - ob.top
                elif current_price < ob.bottom:
                    dist_pts = ob.bottom - current_price
                else:
                    dist_pts = 0.0
                active_obs_list.append(
                    {
                        "key": k,
                        "tf": tf,
                        "ob_type": ob.ob_type,
                        "top": round(float(ob.top), 2),
                        "bottom": round(float(ob.bottom), 2),
                        "mid": round(float(ob.mean_threshold), 2),
                        "formed_time": pd.Timestamp(ob.formed_time).strftime("%Y-%m-%d %H:%M"),
                        "dist_pts": round(float(dist_pts), 1),
                        "touching": bool(touching),
                        "used": bool(is_used),
                    }
                )

        tf_rank = {tf: idx for idx, tf in enumerate(TF_PRIORITY)}
        active_obs_list.sort(
            key=lambda x: (x["used"], not x["touching"], x["dist_pts"], tf_rank.get(x["tf"], 9))
        )

        return {
            "params": asdict(self.params),
            "session": get_session_type(ts_now),
            "is_session_close": is_session_close_bar(ts_now),
            "d1_trend": d1_trend,
            "tf60": tf60_snapshot,
            "ema20_series_60k": ema20_series_60k,
            "pa_markers_5k": pa_markers_5k,
            "active_obs": active_obs_list[:40],
            "pre_alerts": pre_alerts,
            "confirmed_signals": confirmed_signals,
            "pdh": round(float(pdh), 2) if pdh is not None and not pd.isna(pdh) else None,
            "pdl": round(float(pdl), 2) if pdl is not None and not pd.isna(pdl) else None,
        }
