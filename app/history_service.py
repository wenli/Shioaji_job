# -*- coding: utf-8 -*-
"""
期貨歷史資料查詢與技術/結構指標計算服務 (History Explorer Service)

提供安全、參數化的 SQLite 歷史 K 線查詢、日/夜盤時段過濾、
10,000 筆上限保護、區間統計摘要，以及 MA / VWAP / SMC (FVG, OB) / ORB 疊加計算。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from app.strategy.order_block import OrderBlockConfig, OrderBlockTracker

VALID_TIMEFRAMES: Dict[str, str] = {
    "1k": "futures1k",
    "5k": "futures5k",
    "15k": "futures15k",
    "30k": "futures30k",
    "60k": "futures60k",
    "1d": "futures1d",
}

VALID_SESSIONS = {"all", "day", "night"}
ORB_SUPPORTED_TIMEFRAMES = {"1k", "5k", "15k"}
MAX_LIMIT = 10000

_TAIPEI_TZ = timezone(timedelta(hours=8))

_FVG_MIN_GAP_BY_TF: Dict[str, float] = {
    "1k": 1.0,
    "5k": 2.0,
    "15k": 3.0,
    "30k": 3.0,
    "60k": 3.0,
    "1d": 3.0,
}


def _ts_to_taipei_unix(ts_str: str) -> int:
    """Convert naive Asia/Taipei timestamp string ('YYYY-MM-DD HH:MM:SS' or 'YYYY-MM-DD') to Unix seconds."""
    s = str(ts_str).strip()
    if len(s) == 10:
        dt = datetime.strptime(s, "%Y-%m-%d")
    else:
        dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    return int(dt.replace(tzinfo=_TAIPEI_TZ).timestamp())


def _classify_session(ts_str: str, timeframe: str) -> str:
    """Classify a bar timestamp into 日盤 / 夜盤 / 日線 / 其他."""
    if timeframe == "1d":
        return "日線"
    s = str(ts_str).strip()
    if len(s) < 19:
        return "其他"
    t = s[11:19]
    if "08:45:00" <= t <= "14:45:00":
        return "日盤"
    if t >= "15:00:00" or t < "08:45:00":
        return "夜盤"
    return "其他"


def _validate_date_str(date_str: str, field_name: str) -> str:
    """Validate YYYY-MM-DD date string and return normalized string."""
    s = date_str.strip()
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid {field_name} format '{date_str}', expected YYYY-MM-DD.") from exc
    return s


def get_history_metadata(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Inspect available futures tables, contracts, bar counts, and min/max dates."""
    cur = conn.cursor()
    existing_tables = {
        row[0]
        for row in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }

    timeframes_meta: Dict[str, Dict[str, Dict[str, Any]]] = {}
    codes_set = set()

    for tf, table in VALID_TIMEFRAMES.items():
        tf_data: Dict[str, Dict[str, Any]] = {}
        if table in existing_tables:
            rows = cur.execute(
                f"SELECT code, COUNT(*), MIN(ts), MAX(ts) FROM {table} GROUP BY code"
            ).fetchall()
            for row in rows:
                code_val = str(row[0])
                cnt = int(row[1] or 0)
                min_ts = str(row[2]) if row[2] is not None else ""
                max_ts = str(row[3]) if row[3] is not None else ""
                codes_set.add(code_val)
                tf_data[code_val] = {
                    "count": cnt,
                    "min_ts": min_ts,
                    "max_ts": max_ts,
                    "min_date": min_ts[:10] if min_ts else "",
                    "max_date": max_ts[:10] if max_ts else "",
                }
        timeframes_meta[tf] = tf_data

    codes = sorted(codes_set)
    env_code = os.getenv("TARGET_CODE", "TXFR1")
    if env_code in codes:
        default_code = env_code
    elif codes:
        default_code = codes[0]
    else:
        default_code = env_code

    return {
        "codes": codes,
        "default_code": default_code,
        "timeframes": timeframes_meta,
    }


def _build_session_sql_clause(session: str, timeframe: str) -> str:
    """Return parameterized-safe SQL WHERE fragment for Taiwan futures session."""
    if timeframe == "1d" or session == "all":
        return ""
    if session == "day":
        return " AND substr(ts, 12, 8) >= '08:45:00' AND substr(ts, 12, 8) <= '14:45:00'"
    if session == "night":
        return " AND (substr(ts, 12, 8) >= '15:00:00' OR substr(ts, 12, 8) < '08:45:00')"
    return ""


def _compute_ma_indicators(
    df_bars: pd.DataFrame,
    df_warmup: pd.DataFrame,
) -> Dict[str, List[Dict[str, Any]]]:
    """Compute MA5, MA20, MA60 with optional warm-up history for leading accuracy."""
    if df_bars.empty:
        return {"ma5": [], "ma20": [], "ma60": []}

    warmup_len = len(df_warmup)
    if warmup_len > 0:
        combined = pd.concat([df_warmup, df_bars], ignore_index=True)
    else:
        combined = df_bars.reset_index(drop=True)

    closes = combined["close"].astype(float)
    ma5_s = closes.rolling(window=5, min_periods=5).mean().iloc[warmup_len:]
    ma20_s = closes.rolling(window=20, min_periods=20).mean().iloc[warmup_len:]
    ma60_s = closes.rolling(window=60, min_periods=60).mean().iloc[warmup_len:]

    unix_arr = df_bars["unix_ts"].values

    def _to_points(series: pd.Series) -> List[Dict[str, Any]]:
        pts: List[Dict[str, Any]] = []
        for u_ts, val in zip(unix_arr, series.values):
            if not np.isnan(val):
                pts.append({"unix_ts": int(u_ts), "value": round(float(val), 2)})
        return pts

    return {
        "ma5": _to_points(ma5_s),
        "ma20": _to_points(ma20_s),
        "ma60": _to_points(ma60_s),
    }


def _compute_vwap_indicators(
    df_bars: pd.DataFrame,
    timeframe: str,
) -> List[Dict[str, Any]]:
    """Compute session-resetting VWAP (Day 08:45-14:45, Night 15:00-08:44 next day)."""
    if df_bars.empty or timeframe == "1d":
        return []

    session_keys: List[tuple] = []
    for ts_str in df_bars["ts"]:
        s = str(ts_str)
        date_part = s[:10]
        time_part = s[11:19]
        if "08:45:00" <= time_part <= "14:45:00":
            session_keys.append((date_part, "day"))
        elif time_part >= "15:00:00":
            session_keys.append((date_part, "night"))
        else:
            prev_day = (datetime.strptime(date_part, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
            session_keys.append((prev_day, "night"))

    tp = (df_bars["high"].astype(float) + df_bars["low"].astype(float) + df_bars["close"].astype(float)) / 3.0
    vol = df_bars["volume"].astype(float)

    work = pd.DataFrame({
        "session_key": session_keys,
        "tp_vol": tp * vol,
        "vol": vol,
        "unix_ts": df_bars["unix_ts"].values,
    })

    cum_tp_vol = work.groupby("session_key", sort=False)["tp_vol"].cumsum()
    cum_vol = work.groupby("session_key", sort=False)["vol"].cumsum()

    points: List[Dict[str, Any]] = []
    for u_ts, c_tv, c_v in zip(work["unix_ts"].values, cum_tp_vol.values, cum_vol.values):
        if c_v > 0:
            points.append({"unix_ts": int(u_ts), "value": round(float(c_tv / c_v), 2)})
    return points


def _compute_fvg_indicators(
    df_bars: pd.DataFrame,
    timeframe: str,
    max_items: int = 150,
) -> List[Dict[str, Any]]:
    """Detect current-timeframe Bullish/Bearish Fair Value Gaps and track mitigation."""
    n = len(df_bars)
    if n < 3:
        return []

    min_gap = _FVG_MIN_GAP_BY_TF.get(timeframe, 2.0)
    highs = df_bars["high"].astype(float).values
    lows = df_bars["low"].astype(float).values
    ts_arr = df_bars["ts"].values
    unix_arr = df_bars["unix_ts"].values
    last_ts = str(ts_arr[-1])
    last_unix = int(unix_arr[-1])

    fvgs: List[Dict[str, Any]] = []

    for i in range(2, n):
        # Bullish FVG: candle[i].low > candle[i-2].high
        bull_gap = float(lows[i] - highs[i - 2])
        if bull_gap >= min_gap:
            top = float(lows[i])
            bottom = float(highs[i - 2])
            end_ts = last_ts
            end_unix = last_unix
            mitigated = False
            for j in range(i + 1, n):
                if lows[j] <= top:
                    end_ts = str(ts_arr[j])
                    end_unix = int(unix_arr[j])
                    mitigated = True
                    break
            fvgs.append({
                "direction": "BULLISH",
                "start_ts": str(ts_arr[i - 2]),
                "start_unix": int(unix_arr[i - 2]),
                "end_ts": end_ts,
                "end_unix": end_unix,
                "top": round(top, 2),
                "bottom": round(bottom, 2),
                "gap": round(bull_gap, 2),
                "mitigated": mitigated,
            })

        # Bearish FVG: candle[i].high < candle[i-2].low
        bear_gap = float(lows[i - 2] - highs[i])
        if bear_gap >= min_gap:
            top = float(lows[i - 2])
            bottom = float(highs[i])
            end_ts = last_ts
            end_unix = last_unix
            mitigated = False
            for j in range(i + 1, n):
                if highs[j] >= bottom:
                    end_ts = str(ts_arr[j])
                    end_unix = int(unix_arr[j])
                    mitigated = True
                    break
            fvgs.append({
                "direction": "BEARISH",
                "start_ts": str(ts_arr[i - 2]),
                "start_unix": int(unix_arr[i - 2]),
                "end_ts": end_ts,
                "end_unix": end_unix,
                "top": round(top, 2),
                "bottom": round(bottom, 2),
                "gap": round(bear_gap, 2),
                "mitigated": mitigated,
            })

    if len(fvgs) > max_items:
        fvgs = fvgs[-max_items:]
    return fvgs


def _compute_ob_indicators(
    df_bars: pd.DataFrame,
    timeframe: str,
    max_items: int = 60,
) -> List[Dict[str, Any]]:
    """Detect Order Blocks on current timeframe using OrderBlockTracker and resolve lifecycle end."""
    n = len(df_bars)
    if n < 15:
        return []

    df_input = pd.DataFrame({
        "datetime": pd.to_datetime(df_bars["ts"]),
        "open": df_bars["open"].astype(float).values,
        "high": df_bars["high"].astype(float).values,
        "low": df_bars["low"].astype(float).values,
        "close": df_bars["close"].astype(float).values,
        "volume": df_bars["volume"].astype(int).values,
    })

    cfg = OrderBlockConfig(
        swing_window=5,
        require_fvg=True,
        min_fvg_points=2.0 if timeframe == "1k" else 6.0,
        ob_zone_mode="candle",
        max_ob_age_bars=40,
    )

    _, raw_obs = OrderBlockTracker.detect_5k_order_blocks(df_input, cfg)
    if not raw_obs:
        return []

    highs = df_bars["high"].astype(float).values
    lows = df_bars["low"].astype(float).values
    closes = df_bars["close"].astype(float).values
    ts_arr = df_bars["ts"].values
    unix_arr = df_bars["unix_ts"].values

    results: List[Dict[str, Any]] = []
    for ob in raw_obs:
        start_idx = int(ob.formed_idx_5k)
        max_end_idx = min(start_idx + cfg.max_ob_age_bars, n - 1)
        end_idx = max_end_idx
        status = "expired" if (start_idx + cfg.max_ob_age_bars) <= (n - 1) else "active"

        for j in range(start_idx + 1, max_end_idx + 1):
            if ob.ob_type == "BULLISH":
                if closes[j] < ob.bottom:
                    end_idx = j
                    status = "invalidated"
                    break
                if lows[j] <= ob.top:
                    end_idx = j
                    status = "mitigated"
                    break
            else:
                if closes[j] > ob.top:
                    end_idx = j
                    status = "invalidated"
                    break
                if highs[j] >= ob.bottom:
                    end_idx = j
                    status = "mitigated"
                    break

        results.append({
            "ob_id": int(ob.ob_id),
            "direction": ob.ob_type,
            "start_ts": str(ts_arr[start_idx]),
            "start_unix": int(unix_arr[start_idx]),
            "end_ts": str(ts_arr[end_idx]),
            "end_unix": int(unix_arr[end_idx]),
            "top": round(float(ob.top), 2),
            "bottom": round(float(ob.bottom), 2),
            "mean_threshold": round(float(ob.mean_threshold), 2),
            "fvg_size": round(float(ob.fvg_size), 2),
            "status": status,
        })

    if len(results) > max_items:
        results = results[-max_items:]
    return results


def _compute_orb_indicators(
    df_bars: pd.DataFrame,
    timeframe: str,
    orb_minutes: int,
) -> List[Dict[str, Any]]:
    """Compute Day (08:45) and Night (15:00) Opening Range Breakout bands for 1K/5K/15K."""
    if df_bars.empty or timeframe not in ORB_SUPPORTED_TIMEFRAMES:
        return []

    day_end_time = "09:00:00" if orb_minutes == 15 else "09:15:00"
    night_end_time = "15:15:00" if orb_minutes == 15 else "15:30:00"

    groups: Dict[tuple, List[int]] = {}
    ts_list = [str(t) for t in df_bars["ts"]]

    for idx, ts_str in enumerate(ts_list):
        date_part = ts_str[:10]
        time_part = ts_str[11:19]
        if "08:45:00" <= time_part <= "13:45:00":
            key = (date_part, "day")
        elif time_part >= "15:00:00":
            key = (date_part, "night")
        elif time_part <= "05:00:00":
            prev_day = (datetime.strptime(date_part, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
            key = (prev_day, "night")
        else:
            continue
        groups.setdefault(key, []).append(idx)

    highs = df_bars["high"].astype(float).values
    lows = df_bars["low"].astype(float).values
    unix_arr = df_bars["unix_ts"].values

    orbs: List[Dict[str, Any]] = []
    for (sess_date, sess_type), indices in groups.items():
        if sess_type == "day":
            # 1K/5K/15K timestamps are end-stamped; include bars from 08:45..09:00 (or 09:15)
            # Exclude 08:45:00 only if a bar at 08:45:00 wouldn't appear, or include >= 08:45:00 <= end_time
            open_indices = [
                i for i in indices
                if "08:45:00" <= ts_list[i][11:19] <= day_end_time
            ]
            label = f"{sess_date} 日盤 ORB({orb_minutes}m)"
        else:
            open_indices = [
                i for i in indices
                if "15:00:00" <= ts_list[i][11:19] <= night_end_time
            ]
            label = f"{sess_date} 夜盤 ORB({orb_minutes}m)"

        if not open_indices:
            continue

        orb_high = float(np.max(highs[open_indices]))
        orb_low = float(np.min(lows[open_indices]))
        first_idx = indices[0]
        last_idx = indices[-1]

        orbs.append({
            "session_type": sess_type,
            "session_label": label,
            "start_ts": ts_list[first_idx],
            "start_unix": int(unix_arr[first_idx]),
            "end_ts": ts_list[last_idx],
            "end_unix": int(unix_arr[last_idx]),
            "high": round(orb_high, 2),
            "low": round(orb_low, 2),
            "range_pts": round(orb_high - orb_low, 2),
        })

    return orbs


def _empty_query_response(
    code: str,
    timeframe: str,
    session: str,
    start_date: str,
    end_date: str,
    limit: int,
    orb_minutes: int,
) -> Dict[str, Any]:
    return {
        "success": True,
        "query": {
            "code": code,
            "timeframe": timeframe,
            "session": session if timeframe != "1d" else "all",
            "start_date": start_date,
            "end_date": end_date,
            "limit": limit,
            "orb_minutes": orb_minutes,
        },
        "summary": {
            "total_count": 0,
            "returned_count": 0,
            "truncated": False,
            "limit": limit,
            "start_ts": None,
            "end_ts": None,
            "period_open": None,
            "period_high": None,
            "period_low": None,
            "period_close": None,
            "period_change": None,
            "period_change_pct": None,
            "total_volume": 0,
        },
        "kbars": [],
        "indicators": {
            "ma": {"ma5": [], "ma20": [], "ma60": []},
            "vwap": [],
            "fvg": [],
            "ob": [],
            "orb": [],
        },
    }


def query_history_kbars(
    conn: sqlite3.Connection,
    code: str = "TXFR1",
    timeframe: str = "5k",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    session: str = "all",
    include_ma: bool = True,
    include_vwap: bool = False,
    include_fvg: bool = False,
    include_ob: bool = False,
    include_orb: bool = False,
    orb_minutes: int = 15,
    limit: int = MAX_LIMIT,
) -> Dict[str, Any]:
    """Query historical futures K-bars with session filtering, truncation guard, and optional overlays."""
    tf = (timeframe or "5k").lower().strip()
    if tf not in VALID_TIMEFRAMES:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Allowed: {list(VALID_TIMEFRAMES.keys())}")

    sess = (session or "all").lower().strip()
    if sess not in VALID_SESSIONS:
        raise ValueError(f"Unsupported session '{session}'. Allowed: {sorted(VALID_SESSIONS)}")

    if orb_minutes not in (15, 30):
        raise ValueError("orb_minutes must be 15 or 30.")

    if limit < 1 or limit > MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}.")

    code_clean = (code or "").strip()
    if not code_clean:
        raise ValueError("Contract code must not be empty.")

    table = VALID_TIMEFRAMES[tf]
    cur = conn.cursor()

    table_exists = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if not table_exists:
        return _empty_query_response(
            code_clean, tf, sess, start_date or "", end_date or "", limit, orb_minutes
        )

    # Resolve default date range from latest DB timestamp for this contract/timeframe
    if not start_date or not end_date:
        max_row = cur.execute(
            f"SELECT MAX(ts) FROM {table} WHERE code = ?",
            (code_clean,),
        ).fetchone()
        max_ts_str = str(max_row[0]) if max_row and max_row[0] is not None else ""
        if not max_ts_str:
            return _empty_query_response(
                code_clean, tf, sess, start_date or "", end_date or "", limit, orb_minutes
            )
        latest_dt = datetime.strptime(max_ts_str[:10], "%Y-%m-%d")
        resolved_end = _validate_date_str(end_date, "end_date") if end_date else latest_dt.strftime("%Y-%m-%d")
        if start_date:
            resolved_start = _validate_date_str(start_date, "start_date")
        else:
            end_dt = datetime.strptime(resolved_end, "%Y-%m-%d")
            resolved_start = (end_dt - timedelta(days=4)).strftime("%Y-%m-%d")
    else:
        resolved_start = _validate_date_str(start_date, "start_date")
        resolved_end = _validate_date_str(end_date, "end_date")

    if resolved_start > resolved_end:
        raise ValueError(f"start_date ({resolved_start}) must be <= end_date ({resolved_end}).")

    start_ts_bound = f"{resolved_start} 00:00:00"
    end_ts_bound = f"{resolved_end} 23:59:59"
    session_clause = _build_session_sql_clause(sess, tf)

    where_sql = f"code = ? AND ts >= ? AND ts <= ?{session_clause}"
    params: List[Any] = [code_clean, start_ts_bound, end_ts_bound]

    count_row = cur.execute(
        f"SELECT COUNT(*) FROM {table} WHERE {where_sql}",
        params,
    ).fetchone()
    total_count = int(count_row[0] or 0)

    if total_count == 0:
        return _empty_query_response(
            code_clean, tf, sess, resolved_start, resolved_end, limit, orb_minutes
        )

    truncated = total_count > limit
    if truncated:
        rows = cur.execute(
            f"SELECT ts, open, high, low, close, volume FROM {table} WHERE {where_sql} ORDER BY ts DESC LIMIT ?",
            params + [limit],
        ).fetchall()
        rows.reverse()
    else:
        rows = cur.execute(
            f"SELECT ts, open, high, low, close, volume FROM {table} WHERE {where_sql} ORDER BY ts ASC",
            params,
        ).fetchall()

    # Build normalized DataFrame
    df_bars = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df_bars["ts"] = df_bars["ts"].astype(str)
    df_bars["open"] = df_bars["open"].astype(float)
    df_bars["high"] = df_bars["high"].astype(float)
    df_bars["low"] = df_bars["low"].astype(float)
    df_bars["close"] = df_bars["close"].astype(float)
    df_bars["volume"] = df_bars["volume"].fillna(0).astype(int)
    df_bars["unix_ts"] = [_ts_to_taipei_unix(t) for t in df_bars["ts"]]

    # Format kbars response records
    kbars: List[Dict[str, Any]] = []
    prev_close: Optional[float] = None
    for row in df_bars.itertuples(index=False):
        o = float(row.open)
        h = float(row.high)
        l = float(row.low)
        c = float(row.close)
        v = int(row.volume)
        base_price = prev_close if prev_close is not None else o
        chg = round(c - base_price, 2)
        chg_pct = round((chg / base_price) * 100.0, 2) if base_price else 0.0
        prev_close = c
        kbars.append({
            "ts": row.ts,
            "unix_ts": int(row.unix_ts),
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": v,
            "change": chg,
            "change_pct": chg_pct,
            "session": _classify_session(row.ts, tf),
        })

    # Period summary
    p_open = float(df_bars["open"].iloc[0])
    p_high = float(df_bars["high"].max())
    p_low = float(df_bars["low"].min())
    p_close = float(df_bars["close"].iloc[-1])
    p_change = round(p_close - p_open, 2)
    p_change_pct = round((p_change / p_open) * 100.0, 2) if p_open else 0.0
    total_vol = int(df_bars["volume"].sum())

    summary = {
        "total_count": total_count,
        "returned_count": len(kbars),
        "truncated": truncated,
        "limit": limit,
        "start_ts": kbars[0]["ts"],
        "end_ts": kbars[-1]["ts"],
        "period_open": round(p_open, 2),
        "period_high": round(p_high, 2),
        "period_low": round(p_low, 2),
        "period_close": round(p_close, 2),
        "period_change": p_change,
        "period_change_pct": p_change_pct,
        "total_volume": total_vol,
    }

    # Optional indicators
    ma_data: Dict[str, List[Dict[str, Any]]] = {"ma5": [], "ma20": [], "ma60": []}
    if include_ma:
        first_ts = kbars[0]["ts"]
        warmup_rows = cur.execute(
            f"SELECT ts, open, high, low, close, volume FROM {table} WHERE code = ? AND ts < ?{session_clause} ORDER BY ts DESC LIMIT 60",
            [code_clean, first_ts],
        ).fetchall()
        if warmup_rows:
            warmup_rows.reverse()
            df_warmup = pd.DataFrame(warmup_rows, columns=["ts", "open", "high", "low", "close", "volume"])
            df_warmup["close"] = df_warmup["close"].astype(float)
        else:
            df_warmup = pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
        ma_data = _compute_ma_indicators(df_bars, df_warmup)

    vwap_data = _compute_vwap_indicators(df_bars, tf) if include_vwap else []
    fvg_data = _compute_fvg_indicators(df_bars, tf) if include_fvg else []
    ob_data = _compute_ob_indicators(df_bars, tf) if include_ob else []
    orb_data = _compute_orb_indicators(df_bars, tf, orb_minutes) if include_orb else []

    return {
        "success": True,
        "query": {
            "code": code_clean,
            "timeframe": tf,
            "session": sess if tf != "1d" else "all",
            "start_date": resolved_start,
            "end_date": resolved_end,
            "limit": limit,
            "orb_minutes": orb_minutes,
        },
        "summary": summary,
        "kbars": kbars,
        "indicators": {
            "ma": ma_data,
            "vwap": vwap_data,
            "fvg": fvg_data,
            "ob": ob_data,
            "orb": orb_data,
        },
    }
