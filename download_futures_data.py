import argparse
import datetime
import sqlite3
import os
import logging
import time
from pathlib import Path
from typing import Optional
import numpy as np
from dotenv import load_dotenv

# Setup Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# Load Environment Variables
load_dotenv()
PLACEHOLDER_KEYS = {"", "your_shioaji_api_key_here", "your_shioaji_secret_key_here"}
DB_NAME = os.getenv("DB_NAME", "Shioaji.db")


def get_db_name() -> str:
    """Dynamically returns the configured SQLite database path from environment."""
    return os.getenv("DB_NAME", "Shioaji.db").strip() or "Shioaji.db"


def reload_db_name() -> str:
    """Updates module-level DB_NAME cache from current environment and returns it."""
    global DB_NAME
    DB_NAME = get_db_name()
    return DB_NAME


def is_simulation_env() -> bool:
    """Determines whether Shioaji should run in simulation mode.

    Prefers SHIOAJI_ENV ('production' -> False, otherwise True).
    Falls back to legacy SHIOAJI_SIMULATION ('false'/'0'/'no' -> False, otherwise True).
    """
    env_val = os.getenv("SHIOAJI_ENV")
    if env_val is not None and env_val.strip() != "":
        return env_val.strip().lower() != "production"

    sim_val = os.getenv("SHIOAJI_SIMULATION", "True").strip().lower()
    return sim_val not in ("false", "0", "no")


def get_db_connection() -> sqlite3.Connection:
    """Returns a SQLite connection with timeout for busy handling.

    Returns:
        sqlite3.Connection: Database connection.
    """
    db_name = reload_db_name()
    db_path = Path(db_name)
    # Ensure parent dir exists if relative or absolute contains slashes
    if db_path.parent != Path("."):
         db_path.parent.mkdir(parents=True, exist_ok=True)
         
    conn = sqlite3.connect(db_name, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn

def init_db() -> None:
    """Initializes the SQLite database creating required tables for K-lines.
    
    Creates separate tables for 1k, 5k, 15k, 30k, 60k, 1d with PK(code, ts).
    """
    tables = [
        "futures1k", "futures5k", "futures15k",
        "futures30k", "futures60k", "futures1d"
    ]
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    try:
        for table in tables:
            logger.info(f"Checking/Creating table: {table}")
            cursor.execute(f"""
                CREATE TABLE IF NOT EXISTS {table} (
                    code TEXT,
                    ts TIMESTAMP,
                    open REAL,
                    high REAL,
                    low REAL,
                    close REAL,
                    volume INTEGER,
                    PRIMARY KEY (code, ts)
                )
            """)
        conn.commit()
        logger.info("Database initialization successful.")
    except Exception as e:
        logger.error(f"Error initializing database: {e}")
        conn.rollback()
        raise e
    finally:
        conn.close()

def get_last_ts(table: str, code: str) -> str:
    """Gets the latest timestamp for a contract in a table.

    Args:
        table (str): Target table name (e.g., futures1k).
        code (str): Contract code (e.g., TXFR1).

    Returns:
        str: Maximum timestamp found, or "" if none.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(f"SELECT MAX(ts) FROM {table} WHERE code = ?", (code,))
        result = cursor.fetchone()
        if result and result[0] is not None:
            return str(result[0])
        return ""
    except Exception as e:
        logger.error(f"Error getting last ts from {table}: {e}")
        return ""
    finally:
        conn.close()

import pandas as pd

def save_to_db(df: pd.DataFrame, table_name: str, upsert: bool = False) -> int:
    """Saves DataFrame to specified SQLite table.

    Args:
        df (pd.DataFrame): Data to save, must have code, ts, open, high, low, close, volume.
        table_name (str): Target table name.
        upsert (bool): If True, overwrite existing rows with the same (code, ts)
            (used when the Shioaji server is the source of truth for closed bars).
            Defaults to False (INSERT OR IGNORE) to keep existing sync behavior.

    Returns:
        int: Number of rows inserted.
    """
    if df.empty:
        return 0

    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Prepare rows for executemany
    # dataframe order: code, ts, open, high, low, close, volume
    rows = [
        (str(code), str(ts), float(o), float(h), float(l), float(c), int(v))
        for code, ts, o, h, l, c, v in df[['code', 'ts', 'open', 'high', 'low', 'close', 'volume']].itertuples(index=False, name=None)
    ]

    if upsert:
        sql = f"""
            INSERT INTO {table_name}
            (code, ts, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, ts) DO UPDATE SET
                open=excluded.open, high=excluded.high, low=excluded.low,
                close=excluded.close, volume=excluded.volume
        """
    else:
        sql = f"""
            INSERT OR IGNORE INTO {table_name} 
            (code, ts, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """

    try:
        cursor.executemany(sql, rows)
        conn.commit()
        inserted = cursor.rowcount
        # rowcount may be -1 for some drivers, but sqlite executemany returns total if supported
        # or we can check difference in count. Let's return just positive indicators.
        return inserted if inserted >= 0 else len(rows)
    except Exception as e:
        logger.error(f"Error saving to {table_name}: {e}")
        conn.rollback()
        return 0
    finally:
        conn.close()

STANDARD_KBAR_COLS = ['code', 'ts', 'open', 'high', 'low', 'close', 'volume']
_AGG_RULES = {
    'open': 'first',
    'high': 'max',
    'low': 'min',
    'close': 'last',
    'volume': 'sum',
}
_DAY_SESSION_START = datetime.time(8, 45)
_DAY_SESSION_END = datetime.time(13, 45)
_NIGHT_SESSION_START = datetime.time(15, 0)
_NIGHT_SESSION_END = datetime.time(5, 0)
_RESAMPLE_LOOKBACK_DAYS = 16


def _extract_datetime_index(df: pd.DataFrame) -> pd.DatetimeIndex:
    """Returns a DatetimeIndex from df.index or timestamp columns without mutating df."""
    if isinstance(df.index, pd.DatetimeIndex):
        return df.index
    if 'ts_datetime' in df.columns:
        return pd.to_datetime(df['ts_datetime'], errors='coerce')
    if 'ts' in df.columns:
        return pd.to_datetime(df['ts'], errors='coerce')
    raise ValueError("DataFrame index must be a DatetimeIndex or contain a timestamp column.")


def _resolve_code(df: pd.DataFrame, code: Optional[str] = None) -> str:
    if code is not None and str(code).strip() != "":
        return str(code)
    if 'code' in df.columns and not df.empty:
        return str(df['code'].iloc[0])
    return "TXFR1"


def _format_resampled_output(df_res: pd.DataFrame, code: str, ts_fmt: str = '%Y-%m-%d %H:%M:%S') -> pd.DataFrame:
    if df_res.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)
    out = df_res[['open', 'high', 'low', 'close', 'volume']].copy()
    out.index.name = 'ts'
    out['code'] = code
    out = out.reset_index()
    out['ts'] = pd.to_datetime(out['ts']).dt.strftime(ts_fmt)
    return out[STANDARD_KBAR_COLS]


def filter_valid_1k_bars(df: pd.DataFrame) -> pd.DataFrame:
    """Filters 1K K-bars to valid OHLCV bars inside TAIFEX day/night sessions.

    TAIFEX 1K bars are labeled by bar end time:
      - Day session:   08:46:00 ~ 13:45:00  (08:45 < t <= 13:45)
      - Night session: 15:01:00 ~ 05:00:00  (t > 15:00 or t <= 05:00)

    Does not mutate the caller's DataFrame. Returns a DataFrame indexed by
    ascending unique DatetimeIndex with columns ['open', 'high', 'low', 'close', 'volume']
    (plus 'code' if present in input).
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume'])

    dt_index = _extract_datetime_index(df)
    has_code = 'code' in df.columns

    work = pd.DataFrame(index=dt_index)
    work.index.name = 'ts_datetime'
    if has_code:
        work['code'] = df['code'].to_numpy()
    for col in ('open', 'high', 'low', 'close', 'volume'):
        work[col] = pd.to_numeric(df[col], errors='coerce').to_numpy(dtype=float)

    valid_ts = work.index.notna()
    o = work['open'].to_numpy(dtype=float)
    h = work['high'].to_numpy(dtype=float)
    l = work['low'].to_numpy(dtype=float)
    c = work['close'].to_numpy(dtype=float)
    v = work['volume'].to_numpy(dtype=float)

    ohlcv_ok = (
        np.isfinite(o)
        & np.isfinite(h)
        & np.isfinite(l)
        & np.isfinite(c)
        & np.isfinite(v)
        & (o > 0.0)
        & (h > 0.0)
        & (l > 0.0)
        & (c > 0.0)
        & (h >= l)
        & (h >= o)
        & (h >= c)
        & (l <= o)
        & (l <= c)
        & (v >= 0.0)
    )

    work = work.loc[valid_ts & ohlcv_ok]
    if work.empty:
        cols = ['code', 'open', 'high', 'low', 'close', 'volume'] if has_code else ['open', 'high', 'low', 'close', 'volume']
        return pd.DataFrame(columns=cols)

    times = work.index.time
    wd = work.index.dayofweek  # Mon=0 .. Sun=6
    day_mask = (wd <= 4) & (times > _DAY_SESSION_START) & (times <= _DAY_SESSION_END)
    night_eve_mask = (wd <= 4) & (times > _NIGHT_SESSION_START)
    night_morn_mask = (wd >= 1) & (wd <= 5) & (times <= _NIGHT_SESSION_END)
    work = work.loc[day_mask | night_eve_mask | night_morn_mask]
    if work.empty:
        cols = ['code', 'open', 'high', 'low', 'close', 'volume'] if has_code else ['open', 'high', 'low', 'close', 'volume']
        return pd.DataFrame(columns=cols)

    work = work.sort_index()
    work = work[~work.index.duplicated(keep='last')]
    work['volume'] = work['volume'].astype('int64')
    return work


def _resample_session_bars(
    df_clean: pd.DataFrame,
    freq: str,
    shift_minutes: int,
    day_offset: Optional[str] = None,
) -> pd.DataFrame:
    """Resamples valid end-time-labeled 1K bars separately for day and night sessions."""
    if df_clean.empty:
        return pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume'])

    times = df_clean.index.time
    day_mask = (times > _DAY_SESSION_START) & (times <= _DAY_SESSION_END)
    night_mask = (times > _NIGHT_SESSION_START) | (times <= _NIGHT_SESSION_END)

    ohlcv_cols = ['open', 'high', 'low', 'close', 'volume']
    df_day = df_clean.loc[day_mask, ohlcv_cols]
    df_night = df_clean.loc[night_mask, ohlcv_cols]

    parts = []
    if not df_day.empty:
        day_kwargs = dict(closed='right', label='left')
        if day_offset:
            day_kwargs['offset'] = day_offset
        df_day_res = df_day.resample(freq, **day_kwargs).agg(_AGG_RULES)
        df_day_res.dropna(subset=['open'], inplace=True)
        if not df_day_res.empty:
            df_day_res.index = df_day_res.index + pd.Timedelta(minutes=shift_minutes)
            parts.append(df_day_res)

    if not df_night.empty:
        df_night_res = df_night.resample(freq, closed='right', label='left').agg(_AGG_RULES)
        df_night_res.dropna(subset=['open'], inplace=True)
        if not df_night_res.empty:
            df_night_res.index = df_night_res.index + pd.Timedelta(minutes=shift_minutes)
            parts.append(df_night_res)

    if not parts:
        return pd.DataFrame(columns=ohlcv_cols)

    return pd.concat(parts).sort_index()


def aggregate_kbars(df_1k: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Aggregates end-time-labeled 1K K-bars into higher timeframes.

    Uses closed='right', label='left' shifted forward by interval minutes so
    (08:45, 08:50] (i.e. 08:46..08:50) aggregates into the 08:50:00 bar,
    matching TAIFEX / SKCOM conventions.

    Dispatches '30min', '60min', and 'D' to session-aware resamplers.
    """
    if df_1k is None or df_1k.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    code = _resolve_code(df_1k)
    df_clean = filter_valid_1k_bars(df_1k)
    if df_clean.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    if interval == '30min':
        return resample_30k(df_clean, code=code)
    if interval == '60min':
        return resample_60k(df_clean, code=code)
    if interval == 'D':
        return resample_1d(df_clean, code=code)

    resampled = df_clean[['open', 'high', 'low', 'close', 'volume']].resample(
        interval, closed='right', label='left'
    ).agg(_AGG_RULES)
    resampled.dropna(subset=['open'], inplace=True)

    digits = ''.join(filter(str.isdigit, interval))
    if digits and not resampled.empty:
        resampled.index = resampled.index + pd.Timedelta(minutes=int(digits))

    return _format_resampled_output(resampled, code)


def resample_30k(df: pd.DataFrame, code: Optional[str] = None) -> pd.DataFrame:
    """Aggregates 1K K-bars into 30K K-bars aligned to TAIFEX sessions.

    Day session (08:46~13:45) uses offset='15min' -> 09:15, 09:45, ..., 13:45.
    Night session (15:01~05:00) aligns on :00/:30 -> 15:30, 16:00, ..., 05:00.
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    code_val = _resolve_code(df, code)
    df_clean = filter_valid_1k_bars(df)
    if df_clean.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    res = _resample_session_bars(df_clean, freq='30min', shift_minutes=30, day_offset='15min')
    return _format_resampled_output(res, code_val)


def resample_60k(df: pd.DataFrame, code: Optional[str] = None) -> pd.DataFrame:
    """Aggregates 1K K-bars into 60K K-bars aligned to TAIFEX sessions.

    Day session (08:46~13:45) uses offset='45min' -> 09:45, 10:45, 11:45, 12:45, 13:45.
    Night session (15:01~05:00) aligns on the hour -> 16:00, ..., 00:00, ..., 05:00.
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    code_val = _resolve_code(df, code)
    df_clean = filter_valid_1k_bars(df)
    if df_clean.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    res = _resample_session_bars(df_clean, freq='60min', shift_minutes=60, day_offset='45min')
    return _format_resampled_output(res, code_val)


def resample_1d(df: pd.DataFrame, code: Optional[str] = None) -> pd.DataFrame:
    """Aggregates 1K K-bars into TAIFEX full trading-day 1D bars.

    Each trading day combines the previous night session (15:01~05:00) with
    the following available day session (08:46~13:45), naturally handling
    weekends and national holidays without creating Saturday/orphan 1D bars.

    A trailing night session that has not yet connected to a day session is
    omitted (no speculative future trading date). Once the day session begins,
    that day's 1D bar is emitted and updated via upsert until 13:45 close.
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    code_val = _resolve_code(df, code)
    df_clean = filter_valid_1k_bars(df)
    if df_clean.empty:
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    idx = df_clean.index
    times = idx.time
    day_mask = (times > _DAY_SESSION_START) & (times <= _DAY_SESSION_END)
    if not day_mask.any():
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    day_dates = pd.DatetimeIndex(idx[day_mask].normalize().unique()).sort_values()

    trading_dates = pd.Series(pd.NaT, index=idx, dtype='datetime64[ns]')
    trading_dates.iloc[day_mask] = idx[day_mask].normalize()

    night_evening_mask = times > _NIGHT_SESSION_START
    night_morning_mask = times <= _NIGHT_SESSION_END

    for mask, day_shift in ((night_evening_mask, 1), (night_morning_mask, 0)):
        if not mask.any():
            continue
        min_targets = idx[mask].normalize() + pd.Timedelta(days=day_shift)
        positions = day_dates.searchsorted(min_targets, side='left')
        valid_pos = positions < len(day_dates)
        if valid_pos.any():
            mask_indices = np.flatnonzero(mask)[valid_pos]
            trading_dates.iloc[mask_indices] = day_dates[positions[valid_pos]]

    valid_td = trading_dates.notna().to_numpy()
    if not valid_td.any():
        return pd.DataFrame(columns=STANDARD_KBAR_COLS)

    grouped = (
        df_clean.loc[valid_td, ['open', 'high', 'low', 'close', 'volume']]
        .groupby(trading_dates.iloc[valid_td].to_numpy(), sort=True)
        .agg(_AGG_RULES)
    )
    grouped.index = pd.DatetimeIndex(grouped.index)
    return _format_resampled_output(grouped, code_val, ts_fmt='%Y-%m-%d 00:00:00')


def load_1k_from_db(
    code: str,
    start_ts: Optional[str] = None,
    end_ts: Optional[str] = None,
) -> pd.DataFrame:
    """Loads 1K bars for a contract from SQLite ordered chronologically."""
    conn = get_db_connection()
    try:
        clauses = ["code = ?"]
        params: list = [str(code)]
        if start_ts:
            clauses.append("ts >= ?")
            params.append(str(start_ts))
        if end_ts:
            clauses.append("ts <= ?")
            params.append(str(end_ts))
        sql = f"""
            SELECT code, ts, open, high, low, close, volume
            FROM futures1k
            WHERE {' AND '.join(clauses)}
            ORDER BY ts ASC
        """
        df = pd.read_sql_query(sql, conn, params=params)
    finally:
        conn.close()

    if df.empty:
        return pd.DataFrame(columns=['code', 'open', 'high', 'low', 'close', 'volume'])

    df['ts_datetime'] = pd.to_datetime(df['ts'], errors='coerce')
    df = df.set_index('ts_datetime')
    return df[['code', 'ts', 'open', 'high', 'low', 'close', 'volume']]


def download_kbars(api, contract, start_date: str, end_date: str) -> dict:
    """Downloads 1k K-bars, filters valid trading sessions, aggregates HTFs, and upserts all to DB.

    Args:
        api (shioaji.Shioaji): Logged in Shioaji client.
        contract (shioaji.contracts.Contract): Targeted contract object.
        start_date (str): Start date in YYYY-MM-DD.
        end_date (str): End date in YYYY-MM-DD.

    Returns:
        dict: Summary of upserted row counts per interval.
    """
    code = contract.code
    logger.info(f"Downloading 1k K-bars for {code} from {start_date} to {end_date}...")

    try:
        kbars = api.kbars(contract=contract, start=start_date, end=end_date)

        if not kbars or not hasattr(kbars, 'ts') or len(kbars.ts) == 0:
            logger.warning(f"No data returned for {code}.")
            return {}

        # 1. Create and sanitize 1k DataFrame
        df_1k_raw = pd.DataFrame({
            'ts': kbars.ts,
            'open': kbars.Open,
            'high': kbars.High,
            'low': kbars.Low,
            'close': kbars.Close,
            'volume': kbars.Volume,
        })
        df_1k_raw['code'] = code
        df_1k_raw['ts_datetime'] = pd.to_datetime(df_1k_raw['ts'], unit='ns')
        df_1k_raw.set_index('ts_datetime', inplace=True)

        df_1k_valid = filter_valid_1k_bars(df_1k_raw)
        if df_1k_valid.empty:
            logger.warning(f"No valid in-session 1K bars returned for {code}.")
            return {}

        # 2. Upsert clean 1k bars
        stats = {}
        df_1k_save = _format_resampled_output(df_1k_valid, code)
        stats["1k"] = save_to_db(df_1k_save, "futures1k", upsert=True)

        # 3. Reload a 16-calendar-day lookback window from SQLite so cross-midnight,
        #    cross-weekend, and cross-holiday (including Lunar New Year) night sessions
        #    are included when aggregating HTFs.
        start_dt = pd.to_datetime(start_date)
        lookback_start = (start_dt - pd.Timedelta(days=_RESAMPLE_LOOKBACK_DAYS)).strftime('%Y-%m-%d 00:00:00')
        end_bound = f"{end_date} 23:59:59"
        df_window = load_1k_from_db(code, start_ts=lookback_start, end_ts=end_bound)
        if df_window.empty:
            df_window = df_1k_valid
        else:
            df_window = filter_valid_1k_bars(df_window)

        cutoff_ts = f"{start_date} 00:00:00"
        resamplers = (
            ("5k", lambda d: aggregate_kbars(d, "5min")),
            ("15k", lambda d: aggregate_kbars(d, "15min")),
            ("30k", lambda d: resample_30k(d, code=code)),
            ("60k", lambda d: resample_60k(d, code=code)),
            ("1d", lambda d: resample_1d(d, code=code)),
        )

        for name, fn in resamplers:
            logger.info(f"Aggregating to {name}...")
            df_agg = fn(df_window)
            if not df_agg.empty:
                # Never overwrite older bars on the left boundary of the lookback window
                df_agg = df_agg[df_agg['ts'] >= cutoff_ts]
            stats[name] = save_to_db(df_agg, f"futures{name}", upsert=True)

        logger.info(f"Sync Stats for {code}: {stats}")
        return stats

    except Exception as e:
        logger.error(f"Download/Aggregation pipeline failed for {code}: {e}")
        return {}


def backup_database(db_path: str) -> str:
    """Creates a timestamped backup of the SQLite database using the online backup API."""
    src_path = Path(db_path)
    if not src_path.exists():
        raise FileNotFoundError(f"Database file not found: {src_path}")

    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = src_path.with_name(f"{src_path.stem}_backup_{stamp}{src_path.suffix}")
    src_conn = sqlite3.connect(str(src_path), timeout=30.0)
    dst_conn = sqlite3.connect(str(backup_path), timeout=30.0)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    logger.info(f"Database backup created: {backup_path}")
    return str(backup_path)


def rebuild_higher_timeframes(
    code: Optional[str] = None,
    clean_1k: bool = True,
    create_backup: bool = True,
) -> dict:
    """Rebuilds futures5k/15k/30k/60k/1d from futures1k, optionally cleaning invalid 1K rows."""
    db_path = reload_db_name()
    backup_path = backup_database(db_path) if create_backup else None

    conn = get_db_connection()
    removed_1k = {}
    counts = {}
    try:
        cur = conn.cursor()
        if code:
            target_codes = [str(code)]
        else:
            target_codes = [
                str(r[0]) for r in cur.execute("SELECT DISTINCT code FROM futures1k ORDER BY code").fetchall()
            ]

        for sym in target_codes:
            raw_df = pd.read_sql_query(
                "SELECT code, ts, open, high, low, close, volume FROM futures1k WHERE code = ? ORDER BY ts ASC",
                conn,
                params=(sym,),
            )
            if raw_df.empty:
                removed_1k[sym] = 0
                counts[sym] = {"1k": 0, "5k": 0, "15k": 0, "30k": 0, "60k": 0, "1d": 0}
                continue

            valid_df = filter_valid_1k_bars(raw_df)
            valid_ts_set = set(valid_df.index.strftime('%Y-%m-%d %H:%M:%S'))
            raw_ts_parsed = pd.to_datetime(raw_df['ts'], errors='coerce')
            bad_rows = []
            for raw_ts, parsed_ts in zip(raw_df['ts'].tolist(), raw_ts_parsed.tolist()):
                norm_ts = parsed_ts.strftime('%Y-%m-%d %H:%M:%S') if pd.notna(parsed_ts) else None
                if norm_ts not in valid_ts_set:
                    bad_rows.append((sym, str(raw_ts)))

            removed_count = 0
            if clean_1k and bad_rows:
                cur.executemany("DELETE FROM futures1k WHERE code = ? AND ts = ?", bad_rows)
                removed_count = len(bad_rows)
                logger.info(f"Removed {removed_count} invalid/out-of-session 1K bar(s) for {sym}.")
            removed_1k[sym] = removed_count

            rebuilt = {
                "5k": aggregate_kbars(valid_df, "5min"),
                "15k": aggregate_kbars(valid_df, "15min"),
                "30k": resample_30k(valid_df, code=sym),
                "60k": resample_60k(valid_df, code=sym),
                "1d": resample_1d(valid_df, code=sym),
            }

            sym_counts = {"1k": len(valid_df)}
            for tf, df_tf in rebuilt.items():
                table = f"futures{tf}"
                cur.execute(f"DELETE FROM {table} WHERE code = ?", (sym,))
                if not df_tf.empty:
                    rows = [
                        (str(c), str(t), float(o), float(h), float(l), float(cl), int(v))
                        for c, t, o, h, l, cl, v in df_tf[STANDARD_KBAR_COLS].itertuples(index=False, name=None)
                    ]
                    cur.executemany(
                        f"INSERT INTO {table} (code, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                sym_counts[tf] = len(df_tf)
                logger.info(f"Rebuilt {table} for {sym}: {len(df_tf)} rows.")

            conn.commit()
            counts[sym] = sym_counts
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "db_path": db_path,
        "backup_path": backup_path,
        "removed_1k": removed_1k,
        "counts": counts,
    }

import shioaji as sj

def connect_shioaji():
    """Initializes and logs into Shioaji client using current environment credentials.

    Returns:
        tuple[Optional[shioaji.Shioaji], Optional[str]]: (api client or None, error message or None).
    """
    api_key = (os.getenv("SHIOAJI_API_KEY") or "").strip()
    secret_key = (os.getenv("SHIOAJI_SECRET_KEY") or "").strip()
    simulation = is_simulation_env()

    if api_key in PLACEHOLDER_KEYS or secret_key in PLACEHOLDER_KEYS:
        logger.info("尚未設定 Shioaji API 金鑰，以離線模式啟動。")
        return None, "尚未設定 Shioaji API 金鑰"

    try:
        logger.info(f"Initializing Shioaji (Simulation={simulation})...")
        api = sj.Shioaji(simulation=simulation)
        api.login(api_key, secret_key)
        logger.info("Shioaji Login Successful.")
        return api, None
    except Exception as e:
        logger.error(f"Shioaji Login Failed: {e}")
        return None, str(e)


def get_shioaji_client():
    """Initializes and logs into Shioaji client using .env credentials.

    Returns:
        shioaji.Shioaji: Logged in client, or None if failed.
    """
    api, _ = connect_shioaji()
    return api

def sync_to_latest(api, contract) -> dict:
    """Synchronizes K-lines from the last known timestamp up to today.

    Args:
        api (shioaji.Shioaji): Logged in Shioaji client.
        contract (shioaji.contracts.Contract): Targeted contract.

    Returns:
        dict: Sync statistics.
    """
    code = contract.code
    logger.info(f"Checking sync breakpoint for {code}...")
    
    last_ts = get_last_ts("futures1k", code)
    if not last_ts:
        # Default start date if no data exists. 
        # Shioaji futures history starts 2020-03-22
        # Let's default to a safe recent range or full backfill if requested.
        # Here we'll default to 2024-01-01 to avoid massive downloads unless intended
        start_date = os.getenv("DEFAULT_START_DATE", "2024-01-01")
        logger.info(f"No existing data for {code}. Starting full sync from {start_date}")
    else:
        # Convert last_ts to explicitly starting day string
        # Safe to overlap because of INSERT OR IGNORE
        start_date = pd.to_datetime(last_ts).strftime('%Y-%m-%d')
        logger.info(f"Found last TS: {last_ts} ({start_date}). Syncing onward.")

    end_date = pd.Timestamp.now().strftime('%Y-%m-%d')
    
    return download_kbars(api, contract, start_date, end_date)

def refetch_1k_range(
    start_date: str,
    end_date: str,
    code: Optional[str] = None,
    chunk_days: int = 30,
    rebuild: bool = True,
    create_backup: bool = True,
    api=None,
) -> dict:
    """Re-downloads historical 1K bars from Shioaji in safe chunks and upserts them into DB.

    Args:
        start_date: Inclusive start date (YYYY-MM-DD).
        end_date: Inclusive end date (YYYY-MM-DD).
        code: Contract code (defaults to TARGET_CODE or 'TXFR1').
        chunk_days: Number of calendar days per API request chunk.
        rebuild: If True, rebuilds 5k/15k/30k/60k/1d after refetch completes.
        create_backup: If True, creates one online SQLite backup before modifying DB.
        api: Optional pre-logged-in Shioaji client (useful for tests).
    """
    target_code = str(code or os.getenv("TARGET_CODE", "TXFR1")).strip() or "TXFR1"
    start_dt = pd.Timestamp(start_date).normalize()
    end_dt = pd.Timestamp(end_date).normalize()
    if start_dt > end_dt:
        raise ValueError(f"start_date ({start_date}) must be <= end_date ({end_date}).")
    if chunk_days < 1:
        raise ValueError("chunk_days must be >= 1.")

    db_path = reload_db_name()
    backup_path = backup_database(db_path) if create_backup else None

    owns_api = False
    if api is None:
        api, err = connect_shioaji()
        if api is None:
            raise RuntimeError(f"Shioaji login failed: {err}")
        owns_api = True

    chunks = []
    upserted_1k = 0
    try:
        txf = api.Contracts.Futures.TXF
        contract = getattr(txf, target_code) if hasattr(txf, target_code) else txf.TXFR1
        contract_code = str(getattr(contract, "code", target_code))

        cur_start = start_dt
        chunk_idx = 0
        while cur_start <= end_dt:
            cur_end = min(cur_start + pd.Timedelta(days=chunk_days - 1), end_dt)
            c_start = cur_start.strftime("%Y-%m-%d")
            c_end = cur_end.strftime("%Y-%m-%d")
            chunk_idx += 1
            logger.info(f"[Refetch {chunk_idx}] Fetching {contract_code} 1K: {c_start} ~ {c_end}...")

            kbars = api.kbars(contract=contract, start=c_start, end=c_end)
            if not kbars or not hasattr(kbars, "ts") or len(kbars.ts) == 0:
                logger.warning(f"[Refetch {chunk_idx}] Empty response for {c_start} ~ {c_end} (keeping existing rows).")
                chunks.append({"start": c_start, "end": c_end, "raw": 0, "valid": 0, "upserted": 0})
            else:
                df_raw = pd.DataFrame({
                    "ts": kbars.ts,
                    "open": kbars.Open,
                    "high": kbars.High,
                    "low": kbars.Low,
                    "close": kbars.Close,
                    "volume": kbars.Volume,
                })
                df_raw["code"] = contract_code
                df_raw["ts_datetime"] = pd.to_datetime(df_raw["ts"], unit="ns")
                df_raw.set_index("ts_datetime", inplace=True)

                df_valid = filter_valid_1k_bars(df_raw)
                df_save = _format_resampled_output(df_valid, contract_code)
                n_upserted = save_to_db(df_save, "futures1k", upsert=True)
                upserted_1k += n_upserted
                chunks.append({
                    "start": c_start,
                    "end": c_end,
                    "raw": len(df_raw),
                    "valid": len(df_valid),
                    "upserted": n_upserted,
                })
                logger.info(
                    f"[Refetch {chunk_idx}] {c_start} ~ {c_end}: raw={len(df_raw)}, valid={len(df_valid)}, upserted={n_upserted}"
                )

            cur_start = cur_end + pd.Timedelta(days=1)
            if cur_start <= end_dt and owns_api:
                time.sleep(0.3)
    finally:
        if owns_api and api is not None:
            try:
                api.logout()
            except Exception as e:
                logger.warning(f"Shioaji logout warning: {e}")

    rebuild_summary = None
    if rebuild:
        rebuild_summary = rebuild_higher_timeframes(
            code=contract_code,
            clean_1k=True,
            create_backup=False,
        )

    return {
        "db_path": db_path,
        "backup_path": backup_path,
        "code": contract_code,
        "start_date": start_dt.strftime("%Y-%m-%d"),
        "end_date": end_dt.strftime("%Y-%m-%d"),
        "chunks": chunks,
        "upserted_1k": upserted_1k,
        "rebuild_summary": rebuild_summary,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Shioaji futures K-bar downloader and resampler")
    parser.add_argument("--rebuild", action="store_true", help="Rebuild 5k/15k/30k/60k/1d from futures1k")
    parser.add_argument("--refetch", nargs=2, metavar=("START", "END"), default=None, help="Refetch historical 1K bars from Shioaji (upsert) and rebuild HTFs")
    parser.add_argument("--chunk-days", type=int, default=30, help="Calendar days per API chunk for --refetch (default: 30)")
    parser.add_argument("--code", default=None, help="Optional contract code filter for --rebuild / --refetch")
    parser.add_argument("--keep-invalid-1k", action="store_true", help="Do not delete out-of-session/invalid rows from futures1k")
    parser.add_argument("--no-backup", action="store_true", help="Skip creating a backup before --rebuild / --refetch")
    args = parser.parse_args()

    if args.refetch:
        logger.info("Starting Historical 1K Refetch + HTF Rebuild...")
        init_db()
        summary = refetch_1k_range(
            args.refetch[0],
            args.refetch[1],
            code=args.code,
            chunk_days=args.chunk_days,
            rebuild=True,
            create_backup=not args.no_backup,
        )
        print(f"DB Path: {summary['db_path']}")
        print(f"Backup Path: {summary['backup_path']}")
        print(f"Code: {summary['code']} | Range: {summary['start_date']} ~ {summary['end_date']}")
        print(f"Chunks: {len(summary['chunks'])} | Upserted 1K: {summary['upserted_1k']}")
        if summary["rebuild_summary"]:
            print(f"Removed invalid 1K rows: {summary['rebuild_summary']['removed_1k']}")
            print(f"Rebuilt counts: {summary['rebuild_summary']['counts']}")
        logger.info("Refetch + Rebuild Finished.")
    elif args.rebuild:
        logger.info("Starting Higher-Timeframe Rebuild...")
        init_db()
        summary = rebuild_higher_timeframes(
            code=args.code,
            clean_1k=not args.keep_invalid_1k,
            create_backup=not args.no_backup,
        )
        print(f"DB Path: {summary['db_path']}")
        print(f"Backup Path: {summary['backup_path']}")
        print(f"Removed 1K rows: {summary['removed_1k']}")
        print(f"Rebuilt counts: {summary['counts']}")
        logger.info("Rebuild Finished.")
    else:
        logger.info("Starting Database Initialization...")
        init_db()
        logger.info("Finished.")
