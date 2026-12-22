import sys
from pathlib import Path
sys.path.append(str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from contextlib import asynccontextmanager
import os
import pandas as pd
import logging
from pathlib import Path

# Custom Modules
import download_futures_data as dfd
import scheduler_manager as sm
import sqlite3
from typing import Optional
from app.strategy.orb_filters import FilterConfig
from app import history_service
from app import settings_service
from app.strategy import ob_radar_backtest as ob_radar
from app.realtime.ob_radar_live import (
    OBRadarLiveEngine,
    OBRadarLiveParams,
    load_warmup_datasets,
    merge_warmup_and_live,
)

def get_db_path() -> str:
    """Return configured database path (configured via DB_NAME in .env or fallback)."""
    db_path = dfd.get_db_name()
    if not os.path.exists(db_path):
        fallback_path = r"C:\Intel\TW_Stock_K-Line_Chart\SK.db"
        if os.path.exists(fallback_path):
            db_path = fallback_path
    return db_path

def get_db_connection() -> sqlite3.Connection:
    """Helper to connect to the database (configured via DB_NAME in .env or fallback)."""
    db_path = get_db_path()
    
    # Ensure directory exists if needed
    path_obj = Path(db_path)
    if path_obj.parent != Path("."):
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        
    return sqlite3.connect(db_path, timeout=30.0)

# Setup Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)

# Lifespan for Shioaji Init & Scheduler Startup
@asynccontextmanager
async def lifespan(app: FastAPI):
    # 0. Initialize SQLite database tables
    try:
        logger.info("Auto-initializing SQLite database tables...")
        dfd.init_db()
        logger.info("SQLite database tables initialized successfully.")
    except Exception as e:
        logger.exception(f"Failed to auto-initialize SQLite database: {e}")

    # 1. Initialize Shioaji Client
    app.state.api = None
    api = dfd.get_shioaji_client()
    if api:
        app.state.api = api
        # 2. Start Background Scheduler
        sm.start_scheduler(api)
    else:
        logger.warning("Lifespan running in offline mode (Shioaji not logged in). Scheduler did not start.")
        
    yield
    # 3. Shutdown Scheduler
    sm.stop_scheduler()

app = FastAPI(title="Futures Data Downloader Dashboard", lifespan=lifespan)

# Setup Static Files for Frontend
frontend_path = Path("frontend")
frontend_path.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory="frontend"), name="static")

@app.get("/", response_class=HTMLResponse)
async def get_dashboard():
    """Serves the main Dashboard HTML."""
    html_file = frontend_path / "dashboard.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>Frontend Dashboard (dashboard.html) not found.</h1>"

@app.get("/api/status")
def get_status():
    """Returns Database Connection & Latest Timestamps per timeframe."""
    code = os.getenv("TARGET_CODE", "TXFR1")
    intervals = ["1k", "5k", "15k", "30k", "60k", "1d"]
    stats = {}
    
    for iv in intervals:
        table = f"futures{iv}"
        ts = dfd.get_last_ts(table, code)
        if ts:
             formatted_ts = ts
        else:
             formatted_ts = "No Data"
        stats[iv] = formatted_ts

    connected = getattr(app.state, "api", None) is not None
    public_settings = settings_service.get_public_settings()
    return {
        "status": "Online" if connected else "Offline/Unlogged",
        "code": code,
        "sync_stats": stats,
        "needs_setup": public_settings["needs_setup"],
        "db_path": get_db_path(),
        "has_data": stats.get("1k") != "No Data",
    }

@app.post("/api/sync")
def trigger_sync(background_tasks: BackgroundTasks):
    """Triggers a One-Key Sync manual backup in the background."""
    api = getattr(app.state, "api", None)
    if api is None:
         raise HTTPException(status_code=503, detail="Shioaji API 尚未登入，請先於右上角「系統設定」填寫金鑰並連線。")
    code = os.getenv("TARGET_CODE", "TXFR1")
    
    try:
         # Resolving Contract
         if hasattr(api.Contracts.Futures, 'TXF') and hasattr(api.Contracts.Futures.TXF, code):
              contract = getattr(api.Contracts.Futures.TXF, code)
         else:
              contract = api.Contracts.Futures.TXF.TXFR1
    except AttributeError:
         raise HTTPException(status_code=500, detail="Contract TXF lookup failed.")

    # Add task to background tasks to return 200 immediately
    background_tasks.add_task(dfd.sync_to_latest, api, contract)
    
    return {"message": f"Manual sync triggered in background for {code}."}

@app.get("/api/logs")
def get_logs():
    """Stub endpoint for logs readout. In production, hook into log file tail or pipe."""
    # In a fully-blown setting, tail logs.txt
    return {"logs": "Logging streams will output to console/FastAPI console stream."}


# ==============================================================================
# System Settings Wizard API
# ==============================================================================
from pydantic import BaseModel
from typing import List, Optional


class InspectDBRequest(BaseModel):
    db_name: str


class SettingsUpdateRequest(BaseModel):
    api_key: Optional[str] = None
    secret_key: Optional[str] = None
    shioaji_env: str = "simulation"
    db_name: str = "Shioaji.db"
    default_start_date: str = "2024-01-01"
    reconnect: bool = True


@app.get("/api/settings")
def get_settings():
    """取得目前系統設定（不含明文 Secret Key）與連線狀態。"""
    data = settings_service.get_public_settings()
    data["connected"] = getattr(app.state, "api", None) is not None
    return data


@app.post("/api/settings/inspect-db")
def inspect_settings_db(payload: InspectDBRequest):
    """檢查使用者輸入的 SQLite 資料庫路徑是否有效及現有筆數。"""
    code = os.getenv("TARGET_CODE", "TXFR1")
    return settings_service.inspect_db(payload.db_name, code=code)


@app.post("/api/settings")
def update_settings(payload: SettingsUpdateRequest):
    """儲存系統設定至 .env、初始化資料庫並視需求執行 Shioaji 熱重連。"""
    env_mode = (payload.shioaji_env or "").strip().lower()
    if env_mode not in ("simulation", "production"):
        raise HTTPException(
            status_code=400,
            detail="運行環境必須為 simulation 或 production。",
        )

    db_name = (payload.db_name or "").strip()
    if not db_name:
        raise HTTPException(status_code=400, detail="資料庫路徑不可為空白。")

    code = os.getenv("TARGET_CODE", "TXFR1")
    db_check = settings_service.inspect_db(db_name, code=code)
    if db_check["exists"] and not db_check["valid_sqlite"]:
        raise HTTPException(
            status_code=400,
            detail=db_check["error"] or "指定的資料庫檔案無效。",
        )

    default_start_date = (payload.default_start_date or "").strip() or "2024-01-01"
    if not settings_service.validate_date_str(default_start_date):
        raise HTTPException(
            status_code=400,
            detail="首次同步起始日格式錯誤，請使用 YYYY-MM-DD。",
        )

    settings_service.save_env_settings(
        {
            "api_key": payload.api_key,
            "secret_key": payload.secret_key,
            "shioaji_env": env_mode,
            "db_name": db_name,
            "default_start_date": default_start_date,
        }
    )

    try:
        dfd.init_db()
    except Exception as exc:
        logger.exception("初始化資料庫失敗")
        raise HTTPException(status_code=500, detail=f"初始化資料庫失敗：{exc}")

    connected = getattr(app.state, "api", None) is not None
    login_error: Optional[str] = None
    message = "設定已儲存。"

    if payload.reconnect:
        sm.stop_scheduler()
        old_api = getattr(app.state, "api", None)
        if old_api is not None:
            try:
                old_api.logout()
            except Exception:
                pass
        app.state.api = None
        connected = False

        latest = settings_service.get_public_settings()
        if latest["needs_setup"]:
            message = "設定已儲存（目前未填寫 Shioaji API 金鑰，以離線模式運作）。"
        else:
            api, err = dfd.connect_shioaji()
            if api is not None:
                app.state.api = api
                sm.restart_scheduler(api)
                connected = True
                message = "設定已儲存，Shioaji 連線成功！"
            else:
                login_error = err
                message = "設定已儲存，但 Shioaji 連線失敗，請檢查金鑰與環境設定。"

    result = settings_service.get_public_settings()
    result.update(
        {
            "saved": True,
            "connected": connected,
            "login_error": login_error,
            "message": message,
        }
    )
    return result

# ==============================================================================
# SMC Backtest & Optimization API
# ==============================================================================
import tx_backtest as tb

class BacktestRequest(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    start_capital: float = 1000000.0
    risk_pct: float = 0.01
    rr_ratio: float = 3.6
    min_sl: float = 20.0
    contract_type: str = "MTX"
    strategies: List[str] = ["unicorn_model", "silver_bullet"]
    session_filter: str = "both"
    tp_mode: str = "rr"
    entry_mode: str = "limit_pullback"
    limit_wait_bars: int = 15
    max_lots: int = 2
    force_min_lot: bool = True
    slippage_ticks: float = 0.0
    close_at_session_end: bool = True

class OptimizeRequest(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    start_capital: float = 1000000.0
    risk_pct: float = 0.01
    contract_type: str = "MTX"
    session_filter: str = "both"
    strategy: str = "unicorn_model"
    rr_list: Optional[List[float]] = None
    min_sl_list: Optional[List[float]] = None
    tp_mode_list: Optional[List[str]] = None
    entry_mode_list: Optional[List[str]] = None
    limit_wait_bars: int = 15
    max_lots: int = 2
    force_min_lot: bool = True
    slippage_ticks: float = 0.0
    close_at_session_end: bool = True
    sort_by: str = "calmar"
    min_trades: int = 3

class ORBOptimizeRequest(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    start_capital: float = 1000000.0
    risk_pct: float = 0.01
    contract_type: str = "MTX"
    session_filter: str = "both"
    force_min_lot: bool = True
    probe_list: Optional[List[int]] = None
    rr_list: Optional[List[float]] = None
    vol_spike_list: Optional[List[float]] = None
    momentum_list: Optional[List[float]] = None
    sl_mode_list: Optional[List[str]] = None
    vwap_list: Optional[List[bool]] = None
    orb_breakout_ticks: int = 5
    orb_atr_period: int = 14
    orb_atr_multiplier: float = 1.5
    min_sl_points: float = 20.0
    fixed_sl_points: float = 30.0
    max_lots: int = 0
    slippage_ticks: float = 0.0
    retry_after_filter_reject: bool = True
    sort_by: str = "calmar"
    min_trades: int = 5
    enable_volume_spike: bool = True
    vol_ma_period: int = 20
    enable_momentum: bool = True
    enable_over_extension: bool = True
    over_ext_atr_mult: float = 2.0
    over_ext_orb_mult: float = 1.5
    enable_price_action: bool = False
    min_body_ratio: float = 0.4
    max_shadow_ratio: float = 0.5
    enable_range_structure: bool = False
    max_range_atr_mult: float = 2.5
    min_range_atr_mult: float = 0.3

class ORBBacktestRequest(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    start_capital: float = 1000000.0
    risk_pct: float = 0.01
    contract_type: str = "MTX"
    session_filter: str = "both"
    orb_probe_minutes: int = 15
    orb_breakout_ticks: int = 5
    momentum_threshold: float = 0.0003
    vol_spike_ratio: float = 1.2
    rr_ratio: float = 2.0
    orb_atr_period: int = 14
    orb_atr_multiplier: float = 0.0
    force_min_lot: bool = True
    sl_mode: str = "bar_extreme"
    min_sl_points: float = 20.0
    fixed_sl_points: float = 30.0
    max_lots: int = 0
    slippage_ticks: float = 0.0
    retry_after_filter_reject: bool = True
    
    # 6 大過濾管道配置
    enable_volume_spike: bool = True
    vol_ma_period: int = 20
    enable_momentum: bool = True
    mom_day_pct: float = 0.0005
    mom_night_pct: float = 0.0003
    enable_vwap: bool = True
    enable_over_extension: bool = True
    over_ext_atr_mult: float = 2.0
    over_ext_orb_mult: float = 1.5
    enable_price_action: bool = False
    min_body_ratio: float = 0.4
    max_shadow_ratio: float = 0.5
    enable_range_structure: bool = False
    max_range_atr_mult: float = 2.5
    min_range_atr_mult: float = 0.3

@app.post("/api/backtest")
def run_backtest(req: BacktestRequest):
    try:
        # 1. 載入資料
        df_1k, df_5k = tb.load_real_data(
            code='TXFR1', 
            start_date=req.start_date, 
            end_date=req.end_date
        )
        if df_1k.empty or df_5k.empty:
            raise HTTPException(status_code=400, detail="所選日期區間無行情數據。")
            
        # 2. 計算 5K (HTF) SMC 訊號
        df_5k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_5k)
        
        # 3. 對齊合併
        df_merged = tb.TaiwanFuturesSMCEngine.align_and_merge_timeframes(df_1k, df_5k_analyzed)
        
        # 4. 初始化模擬器
        simulator = tb.SMCBacktestSimulator(
            df_merged, 
            start_capital=req.start_capital, 
            contract_type=req.contract_type
        )
        simulator.risk_pct = req.risk_pct
        
        results = {}
        curves = {}
        all_trades = []
        
        # 5. 執行策略
        for strat in req.strategies:
            if strat not in ['unicorn_model', 'silver_bullet', 'turtle_soup', 'rote']:
                continue
            metrics, trades, curve = simulator.run_strategy(
                strat, 
                rr_ratio=req.rr_ratio, 
                min_sl=req.min_sl,
                session_filter=req.session_filter,
                tp_mode=req.tp_mode,
                entry_mode=req.entry_mode,
                limit_wait_bars=req.limit_wait_bars,
                max_lots=req.max_lots,
                force_min_lot=req.force_min_lot,
                slippage_ticks=req.slippage_ticks,
                close_at_session_end=req.close_at_session_end,
            )
            
            # 格式化權益曲線的 timestamp 為字串以便 JSON 序列化
            formatted_curve = [
                {
                    "time": str(pt["time"]),
                    "equity": pt["equity"],
                    "drawdown_pct": pt.get("drawdown_pct", 0.0),
                }
                for pt in curve
            ]
            
            # 格式化交易流水中無法 JSON 序列化的 timestamp 為字串
            formatted_trades = []
            for t in trades:
                t_copy = t.copy()
                t_copy["entry_time"] = str(t_copy["entry_time"])
                t_copy["exit_time"] = str(t_copy["exit_time"])
                formatted_trades.append(t_copy)
                
            results[strat] = {
                "metrics": metrics,
                "order_stats": metrics.get("order_stats", {}),
                "breakdown": metrics.get("breakdown", {}),
                "trades_count": len(trades),
            }
            curves[strat] = formatted_curve
            all_trades.extend(formatted_trades)
            
        all_trades_sorted = sorted(all_trades, key=lambda x: x['entry_time'])
        
        return {
            "success": True,
            "results": results,
            "curves": curves,
            "trades": all_trades_sorted,
            "data_info": {
                "1k_rows": len(df_1k),
                "5k_rows": len(df_5k),
                "start_time": str(df_1k['datetime'].min()),
                "end_time": str(df_1k['datetime'].max())
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("回測執行失敗")
        raise HTTPException(status_code=500, detail=f"回測失敗: {str(e)}")

@app.post("/api/backtest/optimize")
def run_backtest_optimize(req: OptimizeRequest):
    try:
        if req.strategy not in ("unicorn_model", "silver_bullet"):
            raise HTTPException(status_code=400, detail="SMC 參數最佳化僅支援 unicorn_model 與 silver_bullet。")

        # 1. 載入資料
        df_1k, df_5k = tb.load_real_data(
            code='TXFR1', 
            start_date=req.start_date, 
            end_date=req.end_date
        )
        if df_1k.empty or df_5k.empty:
            raise HTTPException(status_code=400, detail="所選日期區間無行情數據。")
            
        # 2. 計算 5K (HTF) SMC 訊號
        df_5k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_5k)
        
        # 3. 對齊合併
        df_merged = tb.TaiwanFuturesSMCEngine.align_and_merge_timeframes(df_1k, df_5k_analyzed)
        
        # 4. 執行優化
        best_rr, best_sl, best_metrics, opt_results = tb.run_parameter_optimization(
            df_merged, 
            contract_type=req.contract_type,
            start_capital=req.start_capital,
            risk_pct=req.risk_pct,
            session_filter=req.session_filter,
            strategy_name=req.strategy,
            rr_list=req.rr_list,
            min_sl_list=req.min_sl_list,
            tp_mode_list=req.tp_mode_list,
            entry_mode_list=req.entry_mode_list,
            limit_wait_bars=req.limit_wait_bars,
            max_lots=req.max_lots,
            force_min_lot=req.force_min_lot,
            slippage_ticks=req.slippage_ticks,
            close_at_session_end=req.close_at_session_end,
            sort_by=req.sort_by,
            min_trades=req.min_trades,
        )
        
        return {
            "success": True,
            "strategy": req.strategy,
            "total_evaluated": len(opt_results),
            "best_rr": best_rr,
            "best_sl": best_sl,
            "best_metrics": best_metrics,
            "opt_results": opt_results
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("參數優化執行失敗")
        raise HTTPException(status_code=500, detail=f"優化失敗: {str(e)}")


# ==============================================================================
# OB 觸及即時雷達 · 期貨 3 模型回測 API
# ==============================================================================
class OBRadarBacktestRequest(BaseModel):
    code: str = "TXFR1"
    contract_type: str = "MTX"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    strategy: str = "resonance"
    direction: str = "both"
    session_filter: str = "both"
    holding_mode: str = "day_trade"
    max_hold_days: int = 5
    initial_capital: float = 1_000_000.0
    risk_pct: float = 1.0
    max_lots: int = 2
    slippage_ticks: float = 0.0
    exit_mode: str = "split_tp"
    rr1: Optional[float] = None
    rr2: Optional[float] = None
    breakeven_rr: float = 0.0
    use_daily_trend_filter: bool = False
    grade_filter: str = "S+_A"
    pa_filter: str = "all"
    sl_atr_mult: float = 0.8
    monitor_tf: str = "all"
    swing_window: int = 3
    min_fvg_points: float = 2.0
    right_confirm_lookback: int = 6

    def to_config(self) -> ob_radar.OBRadarConfig:
        return ob_radar.OBRadarConfig(
            code=self.code,
            contract_type=self.contract_type,
            start_date=self.start_date,
            end_date=self.end_date,
            strategy=self.strategy,
            direction=self.direction,
            session_filter=self.session_filter,
            holding_mode=self.holding_mode,
            max_hold_days=self.max_hold_days,
            initial_capital=self.initial_capital,
            risk_pct=self.risk_pct,
            max_lots=self.max_lots,
            slippage_ticks=self.slippage_ticks,
            exit_mode=self.exit_mode,
            rr1=self.rr1,
            rr2=self.rr2,
            breakeven_rr=self.breakeven_rr,
            use_daily_trend_filter=self.use_daily_trend_filter,
            grade_filter=self.grade_filter,
            pa_filter=self.pa_filter,
            sl_atr_mult=self.sl_atr_mult,
            monitor_tf=self.monitor_tf,
            swing_window=self.swing_window,
            min_fvg_points=self.min_fvg_points,
            right_confirm_lookback=self.right_confirm_lookback,
        )


@app.post("/api/ob-radar/backtest")
async def api_ob_radar_backtest(req: OBRadarBacktestRequest):
    """執行單一模型 OB 觸及即時雷達期貨回測。"""
    try:
        cfg = req.to_config()
        return ob_radar.run_ob_radar_backtest(cfg, db_path=get_db_path())
    except FileNotFoundError as fnf:
        raise HTTPException(status_code=404, detail=str(fnf))
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.exception("OB 雷達回測失敗")
        raise HTTPException(status_code=500, detail=f"OB 雷達回測失敗: {str(e)}")


@app.post("/api/ob-radar/backtest/compare")
async def api_ob_radar_backtest_compare(req: OBRadarBacktestRequest):
    """一鍵對比三大 OB 雷達模型 (共用資料庫查詢與多時區 OB 偵測)。"""
    try:
        cfg = req.to_config()
        return ob_radar.run_ob_radar_compare(cfg, db_path=get_db_path())
    except FileNotFoundError as fnf:
        raise HTTPException(status_code=404, detail=str(fnf))
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.exception("OB 雷達三模式對比失敗")
        raise HTTPException(status_code=500, detail=f"OB 雷達對比失敗: {str(e)}")

@app.post("/api/backtest/orb/optimize")
def run_orb_optimize(req: ORBOptimizeRequest):
    try:
        # 1. 載入資料 (只需要 1K 資料)
        df_1k, _ = tb.load_real_data(
            code='TXFR1', 
            start_date=req.start_date, 
            end_date=req.end_date
        )
        if df_1k.empty:
            raise HTTPException(status_code=400, detail="所選日期區間無行情數據。")
            
        base_filter_cfg = {
            "enable_volume_spike": req.enable_volume_spike,
            "vol_ma_period": req.vol_ma_period,
            "enable_momentum": req.enable_momentum,
            "enable_over_extension": req.enable_over_extension,
            "over_ext_atr_mult": req.over_ext_atr_mult,
            "over_ext_orb_mult": req.over_ext_orb_mult,
            "enable_price_action": req.enable_price_action,
            "min_body_ratio": req.min_body_ratio,
            "max_shadow_ratio": req.max_shadow_ratio,
            "enable_range_structure": req.enable_range_structure,
            "max_range_atr_mult": req.max_range_atr_mult,
            "min_range_atr_mult": req.min_range_atr_mult,
        }

        # 2. 執行並行優化
        opt_results, json_path, md_path = tb.run_orb_parameter_optimization(
            df_1k,
            contract_type=req.contract_type,
            start_capital=req.start_capital,
            risk_pct=req.risk_pct,
            session_filter=req.session_filter,
            force_min_lot=req.force_min_lot,
            probe_list=req.probe_list,
            rr_list=req.rr_list,
            vol_spike_list=req.vol_spike_list,
            momentum_list=req.momentum_list,
            sl_mode_list=req.sl_mode_list,
            vwap_list=req.vwap_list,
            breakout_ticks=req.orb_breakout_ticks,
            orb_atr_period=req.orb_atr_period,
            orb_atr_multiplier=req.orb_atr_multiplier,
            min_sl_points=req.min_sl_points,
            fixed_sl_points=req.fixed_sl_points,
            max_lots=req.max_lots,
            slippage_ticks=req.slippage_ticks,
            retry_after_filter_reject=req.retry_after_filter_reject,
            base_filter_config=base_filter_cfg,
            sort_by=req.sort_by,
            min_trades=req.min_trades,
        )
        
        # 取出最佳組合
        best_combination = opt_results[0] if len(opt_results) > 0 else None
        
        return {
            "success": True,
            "total_evaluated": len(opt_results),
            "best_combination": best_combination,
            "report_paths": {
                "json": json_path,
                "markdown": md_path
            },
            "opt_results": opt_results
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("ORB 參數優化執行失敗")
        raise HTTPException(status_code=500, detail=f"優化失敗: {str(e)}")

@app.post("/api/backtest/orb")
def run_orb_backtest(req: ORBBacktestRequest):
    try:
        # 1. 載入資料
        df_1k, _ = tb.load_real_data(
            code='TXFR1', 
            start_date=req.start_date, 
            end_date=req.end_date
        )
        if df_1k.empty:
            raise HTTPException(status_code=400, detail="所選日期區間無行情數據。")
            
        # 2. 初始化模擬器
        simulator = tb.ORBBacktestSimulator(
            df_1k,
            start_capital=req.start_capital,
            contract_type=req.contract_type
        )
        simulator.risk_pct = req.risk_pct
        
        filter_cfg = FilterConfig(
            enable_volume_spike=req.enable_volume_spike,
            vol_spike_ratio=req.vol_spike_ratio,
            vol_ma_period=req.vol_ma_period,
            enable_momentum=req.enable_momentum,
            mom_day_pct=req.mom_day_pct,
            mom_night_pct=req.mom_night_pct,
            enable_vwap=req.enable_vwap,
            enable_over_extension=req.enable_over_extension,
            over_ext_atr_mult=req.over_ext_atr_mult,
            over_ext_orb_mult=req.over_ext_orb_mult,
            enable_price_action=req.enable_price_action,
            min_body_ratio=req.min_body_ratio,
            max_shadow_ratio=req.max_shadow_ratio,
            enable_range_structure=req.enable_range_structure,
            max_range_atr_mult=req.max_range_atr_mult,
            min_range_atr_mult=req.min_range_atr_mult,
        )
        
        # 3. 執行策略
        metrics, trades, curve = simulator.run_strategy(
            orb_probe_minutes=req.orb_probe_minutes,
            orb_breakout_ticks=req.orb_breakout_ticks,
            momentum_threshold=req.momentum_threshold,
            vol_spike_ratio=req.vol_spike_ratio,
            rr_ratio=req.rr_ratio,
            session_filter=req.session_filter,
            orb_atr_period=req.orb_atr_period,
            orb_atr_multiplier=req.orb_atr_multiplier,
            force_min_lot=req.force_min_lot,
            sl_mode=req.sl_mode,
            min_sl_points=req.min_sl_points,
            fixed_sl_points=req.fixed_sl_points,
            filter_config=filter_cfg,
            max_lots=req.max_lots,
            slippage_ticks=req.slippage_ticks,
            retry_after_filter_reject=req.retry_after_filter_reject,
        )
        
        # 格式化
        formatted_curve = [
            {
                "time": str(pt["time"]),
                "equity": pt["equity"],
                "drawdown_pct": pt.get("drawdown_pct", 0.0),
            }
            for pt in curve
        ]
        formatted_trades = []
        for t in trades:
            t_copy = t.copy()
            t_copy["entry_time"] = str(t_copy["entry_time"])
            t_copy["exit_time"] = str(t_copy["exit_time"])
            formatted_trades.append(t_copy)
            
        return {
            "success": True,
            "metrics": metrics,
            "filter_stats": metrics.get("filter_stats", {}),
            "breakdown": metrics.get("breakdown", {}),
            "trades": formatted_trades,
            "curve": formatted_curve,
            "data_info": {
                "1k_rows": len(df_1k),
                "start_time": str(df_1k['datetime'].min()),
                "end_time": str(df_1k['datetime'].max())
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("ORB 回測執行失敗")
        raise HTTPException(status_code=500, detail=f"回測失敗: {str(e)}")

# ==============================================================================
# SMC 流動性獵取假突破反轉 (Sweep Fade) Backtest & Chart API
# ==============================================================================
class SweepFadeBacktestRequest(BaseModel):
    contract_type: str = "MTX"
    start_date: Optional[str] = "2026-05-01"
    end_date: Optional[str] = "2026-06-01"
    start_capital: float = 1_000_000.0
    risk_pct: float = 0.01
    min_penetration: float = 3.0
    max_penetration: float = 35.0
    min_sl_points: float = 30.0
    min_wick_ratio: float = 0.40
    require_wick_gte_body: bool = True
    enable_pdh_pdl: bool = True
    enable_orb_pools: bool = True
    enable_htf_swings: bool = False
    tp1_mode: str = "vwap"
    tp1_fixed_rr: float = 1.5
    tp2_mode: str = "opposite_pool"
    tp2_fixed_rr: float = 3.0
    allowed_hours: Optional[List[int]] = [10, 11, 15, 19, 20, 21, 4]
    enable_trend_filter: bool = True
    ema_fast: int = 9
    ema_slow: int = 21
    enable_dynamic_atr: bool = True
    min_pen_atr_mult: float = 0.08
    max_pen_atr_mult: float = 0.60

@app.post("/api/sweep_fade/backtest")
def run_sweep_fade_backtest_api(req: SweepFadeBacktestRequest):
    try:
        from app.strategy.sweep_fade import SweepFadeConfig, SweepFadeEngine
        from scripts.backtest.run_silver_bullet_comparison import get_db_path, load_historical_data
        import numpy as np

        db_path = get_db_path()
        df_1k, df_5k = load_historical_data(
            db_path=db_path,
            code="TXFR1",
            start_date=req.start_date,
            end_date=req.end_date
        )
        if df_1k.empty or df_5k.empty:
            raise HTTPException(status_code=400, detail="所選日期區間無歷史數據，請確認資料庫。")

        cfg = SweepFadeConfig(
            contract_type=req.contract_type,
            start_capital=req.start_capital,
            risk_pct=req.risk_pct,
            min_penetration=req.min_penetration,
            max_penetration=req.max_penetration,
            min_wick_ratio=req.min_wick_ratio,
            require_wick_gte_body=req.require_wick_gte_body,
            min_sl_points=req.min_sl_points,
            enable_pdh_pdl=req.enable_pdh_pdl,
            enable_orb_pools=req.enable_orb_pools,
            enable_htf_swings=req.enable_htf_swings,
            enable_trend_filter=req.enable_trend_filter,
            ema_fast=req.ema_fast,
            ema_slow=req.ema_slow,
            enable_dynamic_atr=req.enable_dynamic_atr,
            min_pen_atr_mult=req.min_pen_atr_mult,
            max_pen_atr_mult=req.max_pen_atr_mult,
            tp1_mode=req.tp1_mode,
            tp1_fixed_rr=req.tp1_fixed_rr,
            tp2_mode=req.tp2_mode,
            tp2_fixed_rr=req.tp2_fixed_rr,
            allowed_hours=req.allowed_hours
        )

        engine = SweepFadeEngine(df_1k, df_5k, cfg)
        summary, trades, eq_curve = engine.run_backtest()
        df = engine.df

        # 格式化交易流水（確保所有 numpy 形態轉為原生 float/int 以利 JSON 序列化）
        formatted_trades = []
        for t in trades:
            t_copy = dict(t)
            ind = dict(t.get('indicators', {}))
            for k, v in ind.items():
                if isinstance(v, (np.floating, float)):
                    ind[k] = float(v)
                elif isinstance(v, (np.integer, int)):
                    ind[k] = int(v)
            t_copy['indicators'] = ind
            formatted_trades.append(t_copy)

        # 資金曲線抽樣
        if len(eq_curve) > 1200:
            step = max(1, len(eq_curve) // 1200)
            sampled_eq = eq_curve[::step]
            if eq_curve[-1] not in sampled_eq:
                sampled_eq.append(eq_curve[-1])
        else:
            sampled_eq = eq_curve

        # K 線與指標數據裁剪（若總 K 棒超過 15,000 根則預先傳回末尾 3,000 根以保證網頁 60fps 渲染）
        if len(df) > 15000:
            df_chart = df.iloc[-3000:].copy()
        else:
            df_chart = df

        dt_series = pd.to_datetime(df_chart['datetime'])
        unix_times = dt_series.dt.tz_localize('Asia/Taipei').astype('int64') // 10**9

        candlesticks = []
        volumes = []
        vwap_data = []
        pdh_data = []
        pdl_data = []
        orb_h_data = []
        orb_l_data = []

        o_vals = df_chart['open'].values
        h_vals = df_chart['high'].values
        l_vals = df_chart['low'].values
        c_vals = df_chart['close'].values
        v_vals = df_chart['volume'].values
        vwap_vals = df_chart['vwap'].values
        pdh_vals = df_chart['pdh'].values
        pdl_vals = df_chart['pdl'].values
        orb_h_vals = df_chart['orb_high'].values
        orb_l_vals = df_chart['orb_low'].values
        t_vals = unix_times.values

        for idx in range(len(df_chart)):
            t_sec = int(t_vals[idx])
            c_val = float(c_vals[idx])
            o_val = float(o_vals[idx])
            candlesticks.append({
                "time": t_sec,
                "open": o_val,
                "high": float(h_vals[idx]),
                "low": float(l_vals[idx]),
                "close": c_val
            })
            volumes.append({
                "time": t_sec,
                "value": float(v_vals[idx]),
                "color": "rgba(16, 185, 129, 0.4)" if c_val >= o_val else "rgba(239, 68, 68, 0.4)"
            })
            vw = vwap_vals[idx]
            if not np.isnan(vw):
                vwap_data.append({"time": t_sec, "value": round(float(vw), 1)})
            pdh = pdh_vals[idx]
            if not np.isnan(pdh):
                pdh_data.append({"time": t_sec, "value": round(float(pdh), 1)})
            pdl = pdl_vals[idx]
            if not np.isnan(pdl):
                pdl_data.append({"time": t_sec, "value": round(float(pdl), 1)})
            oh = orb_h_vals[idx]
            if not np.isnan(oh):
                orb_h_data.append({"time": t_sec, "value": round(float(oh), 1)})
            ol = orb_l_vals[idx]
            if not np.isnan(ol):
                orb_l_data.append({"time": t_sec, "value": round(float(ol), 1)})

        min_chart_t = t_vals[0] if len(t_vals) > 0 else 0
        max_chart_t = t_vals[-1] if len(t_vals) > 0 else 0

        markers = []
        for t in formatted_trades:
            e_dt = pd.to_datetime(t['entry_time']).tz_localize('Asia/Taipei')
            e_t = int(e_dt.timestamp())
            x_dt = pd.to_datetime(t['exit_time']).tz_localize('Asia/Taipei')
            x_t = int(x_dt.timestamp())

            if min_chart_t <= e_t <= max_chart_t:
                is_buy = (t['side'] == 'BUY')
                markers.append({
                    "time": e_t,
                    "position": "belowBar" if is_buy else "aboveBar",
                    "color": "#10b981" if is_buy else "#ef4444",
                    "shape": "arrowUp" if is_buy else "arrowDown",
                    "text": f"#{t['trade_no']} {t['side']} {t['lots']}口 @{t['entry_price']:.0f}"
                })

            if min_chart_t <= x_t <= max_chart_t:
                is_tp = t['pnl_points'] > 0
                is_be = "BE" in t['exit_reason']
                col = "#10b981" if (t['stage'] in ['TP1', 'TP2'] and is_tp) else ("#f59e0b" if is_be else "#ef4444")
                markers.append({
                    "time": x_t,
                    "position": "aboveBar" if t['side'] == 'BUY' else "belowBar",
                    "color": col,
                    "shape": "circle",
                    "text": f"{t['stage']}: {t['exit_reason']} ({t['pnl_points']:+.1f}點)"
                })

        # 快取至 app.state
        app.state.latest_sweep_fade_cache = {
            "df": df,
            "trades": formatted_trades,
            "contract": req.contract_type
        }

        return {
            "success": True,
            "summary": summary,
            "equity_curve": sampled_eq,
            "trades": formatted_trades,
            "chart_data": {
                "candlesticks": candlesticks,
                "volumes": volumes,
                "vwap": vwap_data,
                "pdh": pdh_data,
                "pdl": pdl_data,
                "orb_high": orb_h_data,
                "orb_low": orb_l_data,
                "markers": markers,
                "loaded_bars": len(candlesticks),
                "total_bars": len(df)
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("SMC Sweep Fade 回測執行失敗")
        raise HTTPException(status_code=500, detail=f"回測失敗: {str(e)}")

@app.get("/api/sweep_fade/trade_chart")
def get_sweep_fade_trade_chart(trade_no: int, pre_bars: int = 150, post_bars: int = 150):
    cache = getattr(app.state, 'latest_sweep_fade_cache', None)
    if not cache or "df" not in cache:
        raise HTTPException(status_code=404, detail="尚無回測快取資料，請先執行一次回測。")

    trades = cache["trades"]
    target_trade = next((t for t in trades if t["trade_no"] == trade_no), None)
    if not target_trade:
        raise HTTPException(status_code=404, detail=f"找不到交易編號 #{trade_no}")

    df = cache["df"]
    import numpy as np

    e_time_str = target_trade["entry_time"]
    x_time_str = target_trade["exit_time"]

    match_e = df[df['datetime'] == e_time_str]
    match_x = df[df['datetime'] == x_time_str]

    if match_e.empty:
        raise HTTPException(status_code=404, detail="無法定位該進場時間點。")

    idx_e = match_e.index[0]
    idx_x = match_x.index[0] if not match_x.empty else idx_e

    start_idx = max(0, idx_e - pre_bars)
    end_idx = min(len(df), idx_x + post_bars + 1)
    df_window = df.iloc[start_idx:end_idx].copy()

    dt_series = pd.to_datetime(df_window['datetime'])
    unix_times = dt_series.dt.tz_localize('Asia/Taipei').astype('int64') // 10**9

    candlesticks = []
    volumes = []
    vwap_data = []
    pdh_data = []
    pdl_data = []
    orb_h_data = []
    orb_l_data = []

    o_vals = df_window['open'].values
    h_vals = df_window['high'].values
    l_vals = df_window['low'].values
    c_vals = df_window['close'].values
    v_vals = df_window['volume'].values
    vwap_vals = df_window['vwap'].values
    pdh_vals = df_window['pdh'].values
    pdl_vals = df_window['pdl'].values
    orb_h_vals = df_window['orb_high'].values
    orb_l_vals = df_window['orb_low'].values
    t_vals = unix_times.values

    for idx in range(len(df_window)):
        t_sec = int(t_vals[idx])
        c_val = float(c_vals[idx])
        o_val = float(o_vals[idx])
        candlesticks.append({
            "time": t_sec,
            "open": o_val,
            "high": float(h_vals[idx]),
            "low": float(l_vals[idx]),
            "close": c_val
        })
        volumes.append({
            "time": t_sec,
            "value": float(v_vals[idx]),
            "color": "rgba(16, 185, 129, 0.4)" if c_val >= o_val else "rgba(239, 68, 68, 0.4)"
        })
        vw = vwap_vals[idx]
        if not np.isnan(vw):
            vwap_data.append({"time": t_sec, "value": round(float(vw), 1)})
        pdh = pdh_vals[idx]
        if not np.isnan(pdh):
            pdh_data.append({"time": t_sec, "value": round(float(pdh), 1)})
        pdl = pdl_vals[idx]
        if not np.isnan(pdl):
            pdl_data.append({"time": t_sec, "value": round(float(pdl), 1)})
        oh = orb_h_vals[idx]
        if not np.isnan(oh):
            orb_h_data.append({"time": t_sec, "value": round(float(oh), 1)})
        ol = orb_l_vals[idx]
        if not np.isnan(ol):
            orb_l_data.append({"time": t_sec, "value": round(float(ol), 1)})

    e_t = int(pd.to_datetime(target_trade['entry_time']).tz_localize('Asia/Taipei').timestamp())
    x_t = int(pd.to_datetime(target_trade['exit_time']).tz_localize('Asia/Taipei').timestamp())
    is_buy = (target_trade['side'] == 'BUY')
    is_tp = target_trade['pnl_points'] > 0
    is_be = "BE" in target_trade['exit_reason']
    col = "#10b981" if (target_trade['stage'] in ['TP1', 'TP2'] and is_tp) else ("#f59e0b" if is_be else "#ef4444")

    markers = [
        {
            "time": e_t,
            "position": "belowBar" if is_buy else "aboveBar",
            "color": "#10b981" if is_buy else "#ef4444",
            "shape": "arrowUp" if is_buy else "arrowDown",
            "text": f"進場 #{target_trade['trade_no']} {target_trade['side']} @{target_trade['entry_price']:.0f}"
        },
        {
            "time": x_t,
            "position": "aboveBar" if is_buy else "belowBar",
            "color": col,
            "shape": "circle",
            "text": f"出場: {target_trade['exit_reason']} ({target_trade['pnl_points']:+.1f}點)"
        }
    ]

    return {
        "success": True,
        "trade": target_trade,
        "entry_time_sec": e_t,
        "exit_time_sec": x_t,
        "chart_data": {
            "candlesticks": candlesticks,
            "volumes": volumes,
            "vwap": vwap_data,
            "pdh": pdh_data,
            "pdl": pdl_data,
            "orb_high": orb_h_data,
            "orb_low": orb_l_data,
            "markers": markers,
            "loaded_bars": len(candlesticks),
            "total_bars": len(df)
        }
    }

@app.get("/api/backtest/trade_chart")
def get_trade_chart(entry_time: str, exit_time: str, pre_bars: int = 120, post_bars: int = 60):
    import sqlite3
    try:
        # 強制轉為整數防 SQL 注入
        pre_bars = int(pre_bars)
        post_bars = int(post_bars)

        try:
            conn = get_db_connection()
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"無法連接資料庫: {str(e)}")
        
        # 1. 取得 1K 範圍
        c = conn.cursor()
        c.execute(
            f"SELECT ts FROM futures1k WHERE code='TXFR1' AND ts < ? ORDER BY ts DESC LIMIT {pre_bars};",
            (entry_time,)
        )
        rows_pre = c.fetchall()
        start_ts_1k = rows_pre[-1][0] if rows_pre else entry_time
        
        c.execute(
            f"SELECT ts FROM futures1k WHERE code='TXFR1' AND ts > ? ORDER BY ts ASC LIMIT {post_bars};",
            (exit_time,)
        )
        rows_post = c.fetchall()
        end_ts_1k = rows_post[-1][0] if rows_post else exit_time
        
        df_1k = pd.read_sql_query(
            "SELECT ts, Open as open, High as high, Low as low, Close as close FROM futures1k WHERE code='TXFR1' AND ts >= ? AND ts <= ? ORDER BY ts ASC;",
            conn,
            params=(start_ts_1k, end_ts_1k)
        )
        
        # 2. 取得 5K 範圍
        c.execute(
            f"SELECT ts FROM futures5k WHERE code='TXFR1' AND ts < ? ORDER BY ts DESC LIMIT {pre_bars};",
            (entry_time,)
        )
        rows_pre_5k = c.fetchall()
        start_ts_5k = rows_pre_5k[-1][0] if rows_pre_5k else entry_time
        
        c.execute(
            f"SELECT ts FROM futures5k WHERE code='TXFR1' AND ts > ? ORDER BY ts ASC LIMIT {post_bars};",
            (exit_time,)
        )
        rows_post_5k = c.fetchall()
        end_ts_5k = rows_post_5k[-1][0] if rows_post_5k else exit_time
        
        df_5k = pd.read_sql_query(
            "SELECT ts, Open as open, High as high, Low as low, Close as close FROM futures5k WHERE code='TXFR1' AND ts >= ? AND ts <= ? ORDER BY ts ASC;",
            conn,
            params=(start_ts_5k, end_ts_5k)
        )
        
        conn.close()
        
        return {
            "success": True,
            "kbars_1k": df_1k.to_dict(orient="records"),
            "kbars_5k": df_5k.to_dict(orient="records")
        }
    except Exception as e:
        logger.exception("讀取交易K線圖數據失敗")
        raise HTTPException(status_code=500, detail=f"讀取圖表數據失敗: {str(e)}")

@app.get("/trade_detail", response_class=HTMLResponse)
async def get_trade_detail_page():
    """Serves the Trade Review Candlestick Dashboard HTML."""
    html_file = frontend_path / "trade_detail.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>Trade Review Page (trade_detail.html) not found.</h1>"

@app.get("/orb_trade_detail", response_class=HTMLResponse)
async def get_orb_trade_detail_page():
    """Serves the ORB Trade Review Candlestick Dashboard HTML."""
    html_file = frontend_path / "orb_trade_detail.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>ORB Trade Review Page (orb_trade_detail.html) not found.</h1>"


@app.get("/live", response_class=HTMLResponse)
async def get_live_terminal():
    """Serves the SMC Real-time Trading Terminal HTML."""
    html_file = frontend_path / "live_terminal.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>Live Terminal (live_terminal.html) not found.</h1>"

@app.get("/orb_terminal", response_class=HTMLResponse)
async def get_orb_terminal():
    """Serves the ORB Real-time Trading Terminal HTML."""
    html_file = frontend_path / "orb_terminal.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>ORB Terminal (orb_terminal.html) not found.</h1>"

@app.get("/sweep_fade", response_class=HTMLResponse)
async def get_sweep_fade_ui():
    """Serves the SMC Sweep Fade Backtest Web UI HTML."""
    html_file = frontend_path / "sweep_fade_ui.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>SMC Sweep Fade UI (sweep_fade_ui.html) not found.</h1>"

@app.get("/order_block", response_class=HTMLResponse)
async def get_order_block_ui():
    """Serves the SMC Order Block Backtest Web UI HTML."""
    html_file = frontend_path / "order_block_ui.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>SMC Order Block UI (order_block_ui.html) not found.</h1>"


@app.get("/orb_backtest", response_class=HTMLResponse)
async def get_orb_backtest_ui():
    """Serves the Dedicated Full-Width ORB Strategy Backtest & Optimizer Web UI."""
    html_file = frontend_path / "orb_backtest_ui.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>ORB Backtest UI (orb_backtest_ui.html) not found.</h1>"


@app.get("/smc_backtest", response_class=HTMLResponse)
async def get_smc_backtest_ui():
    """Serves the Dedicated Full-Width SMC Strategy Backtest & Optimizer Web UI."""
    html_file = frontend_path / "smc_backtest_ui.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>SMC Backtest UI (smc_backtest_ui.html) not found.</h1>"


# ==============================================================================
# Historical Futures Data Explorer API & Page
# ==============================================================================
@app.get("/history", response_class=HTMLResponse)
async def get_history_explorer():
    """Serves the Historical Futures K-Line Explorer Web UI HTML."""
    html_file = frontend_path / "history_explorer.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<h1>History Explorer (history_explorer.html) not found.</h1>"


@app.get("/api/history/meta")
def get_history_meta():
    """Returns available futures contracts, timeframes, bar counts, and date bounds."""
    conn = None
    try:
        conn = get_db_connection()
        return {"success": True, **history_service.get_history_metadata(conn)}
    except Exception as e:
        logger.exception("讀取歷史資料中繼資訊失敗")
        raise HTTPException(status_code=500, detail=f"讀取歷史中繼資訊失敗: {str(e)}")
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/history/kbars")
def get_history_kbars(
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
    limit: int = history_service.MAX_LIMIT,
):
    """Queries historical futures K-bars with session filtering and optional indicators."""
    conn = None
    try:
        conn = get_db_connection()
        return history_service.query_history_kbars(
            conn=conn,
            code=code,
            timeframe=timeframe,
            start_date=start_date,
            end_date=end_date,
            session=session,
            include_ma=include_ma,
            include_vwap=include_vwap,
            include_fvg=include_fvg,
            include_ob=include_ob,
            include_orb=include_orb,
            orb_minutes=orb_minutes,
            limit=limit,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.exception("查詢歷史 K 線失敗")
        raise HTTPException(status_code=500, detail=f"查詢歷史 K 線失敗: {str(e)}")
    finally:
        if conn is not None:
            conn.close()


# ==============================================================================
# SMC 機構訂單塊 (Order Block) Backtest & Chart API
# ==============================================================================
class OrderBlockBacktestRequest(BaseModel):
    contract_type: str = "MTX"
    start_date: Optional[str] = "2026-01-01"
    end_date: Optional[str] = "2026-09-16"
    start_capital: float = 1_000_000.0
    risk_pct: float = 0.01
    max_lots: int = 2
    swing_window: int = 5
    min_fvg_points: float = 6.0
    max_ob_age_bars: int = 40
    min_wick_ratio: float = 0.35
    min_sl_points: float = 25.0
    require_confirmation: bool = True
    enable_trend_filter: bool = True
    tp1_mode: str = "fixed_rr"
    tp1_fixed_rr: float = 2.0
    tp2_mode: str = "fixed_rr"
    tp2_fixed_rr: float = 3.0
    allowed_hours: Optional[List[int]] = [10, 11, 20]

@app.post("/api/order_block/backtest")
def run_order_block_backtest_api(req: OrderBlockBacktestRequest):
    try:
        from app.strategy.order_block import OrderBlockConfig, OrderBlockEngine
        from scripts.backtest.run_silver_bullet_comparison import get_db_path, load_historical_data
        import numpy as np

        db_path = get_db_path()
        df_1k, df_5k = load_historical_data(
            db_path=db_path,
            code="TXFR1",
            start_date=req.start_date,
            end_date=req.end_date
        )
        if df_1k.empty or df_5k.empty:
            raise HTTPException(status_code=400, detail="所選日期區間無歷史數據，請確認資料庫。")

        cfg = OrderBlockConfig(
            contract_type=req.contract_type,
            start_capital=req.start_capital,
            risk_pct=req.risk_pct,
            max_lots=req.max_lots,
            swing_window=req.swing_window,
            min_fvg_points=req.min_fvg_points,
            max_ob_age_bars=req.max_ob_age_bars,
            min_wick_ratio=req.min_wick_ratio,
            min_sl_points=req.min_sl_points,
            require_confirmation=req.require_confirmation,
            enable_trend_filter=req.enable_trend_filter,
            tp1_mode=req.tp1_mode,
            tp1_fixed_rr=req.tp1_fixed_rr,
            tp2_mode=req.tp2_mode,
            tp2_fixed_rr=req.tp2_fixed_rr,
            allowed_hours=req.allowed_hours
        )

        engine = OrderBlockEngine(df_1k, df_5k, cfg)
        summary, trades, eq_curve = engine.run_backtest()
        df = engine.df

        formatted_trades = []
        for t in trades:
            t_copy = dict(t)
            ind = dict(t.get('indicators', {}))
            for k, v in ind.items():
                if isinstance(v, (np.floating, float)):
                    ind[k] = float(v)
                elif isinstance(v, (np.integer, int)):
                    ind[k] = int(v)
            t_copy['indicators'] = ind
            formatted_trades.append(t_copy)

        def sample_curve(curve, max_points=1200):
            if len(curve) <= max_points:
                return curve
            step = max(1, len(curve) // max_points)
            sampled = curve[::step]
            if curve[-1] not in sampled:
                sampled.append(curve[-1])
            return sampled

        sampled_eq = sample_curve(eq_curve)

        app.state.latest_order_block_cache = {
            "df": df,
            "trades": formatted_trades,
            "contract": req.contract_type
        }

        return {
            "success": True,
            "summary": summary,
            "equity_curve": sampled_eq,
            "trades": formatted_trades
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("SMC Order Block 回測執行失敗")
        raise HTTPException(status_code=500, detail=f"回測失敗: {str(e)}")


# ==============================================================================
# WebSocket Real-Time Pushing & Replay Simulator Engine
# ==============================================================================
def get_session(dt):
    t = dt.time()
    if (t >= datetime.strptime("08:45", "%H:%M").time()) and (t <= datetime.strptime("13:45", "%H:%M").time()):
        return 'day'
    else:
        return 'night'

from fastapi import WebSocket, WebSocketDisconnect
import asyncio
import json
from datetime import datetime, timedelta
import sqlite3

class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        for connection in self.active_connections:
            try:
                await connection.send_json(message)
            except Exception:
                pass

manager = ConnectionManager()
active_replay_task = None
active_worker_kind = None


def _call_realtime_orb_status(df_1k: pd.DataFrame, orb_params: dict, is_forming_last_bar: bool = False) -> dict:
    """安全轉發 orb_params 至 tb.calculate_realtime_orb_status。"""
    allowed_keys = {
        "orb_probe_minutes",
        "orb_breakout_ticks",
        "momentum_threshold",
        "vol_spike_ratio",
        "session_filter",
        "orb_atr_period",
        "orb_atr_multiplier",
        "filter_config",
        "rr_ratio",
        "sl_mode",
        "min_sl_points",
        "fixed_sl_points",
        "contract_type",
        "start_capital",
        "risk_pct",
        "max_lots",
        "force_min_lot",
        "slippage_ticks",
        "retry_after_filter_reject",
    }
    kwargs = {k: v for k, v in (orb_params or {}).items() if k in allowed_keys}
    kwargs["is_forming_last_bar"] = is_forming_last_bar
    return tb.calculate_realtime_orb_status(df_1k, **kwargs)

class RealTimeQuoteStreamer:
    """
    Shioaji 實盤行情串流管理器。
    採用多執行緒安全 asyncio.Queue，並與 SQLite 歷史 1K K線數據拼接，
    實時計算 1K/5K/15K/60K SMC 指標並向前端廣播。
    內建三重守護 Tick / K 棒缺漏自動回補系統 (Gap Recovery & Forward-Fill)。
    """
    def __init__(self):
        self.api = None
        self.queue = asyncio.Queue()
        self.worker_task = None
        self.heartbeat_task = None
        self.df_1k_real = pd.DataFrame()
        self.subscribed_contract = None
        self.is_active = False
        self.loop = None
        self.orb_params = {
            "orb_probe_minutes": 15,
            "orb_breakout_ticks": 5,
            "momentum_threshold": 0.0005,
            "vol_spike_ratio": 1.5,
            "session_filter": "day",
            "orb_atr_period": 14,
            "orb_atr_multiplier": 1.5,
            "rr_ratio": 3.0,
            "sl_mode": "atr_dynamic",
            "min_sl_points": 20.0,
            "fixed_sl_points": 30.0,
            "contract_type": "MTX",
            "start_capital": 1_000_000.0,
            "risk_pct": 0.01,
            "max_lots": 2,
            "force_min_lot": True,
            "slippage_ticks": 0.0,
            "retry_after_filter_reject": True,
            "filter_config": {
                "enable_volume_spike": True,
                "vol_spike_ratio": 1.5,
                "vol_ma_period": 20,
                "enable_momentum": True,
                "mom_day_pct": 0.0005,
                "mom_night_pct": 0.0003,
                "enable_vwap": True,
                "enable_over_extension": True,
                "over_ext_atr_mult": 2.0,
                "over_ext_orb_mult": 1.5,
                "enable_price_action": False,
                "min_body_ratio": 0.4,
                "max_shadow_ratio": 0.5,
                "enable_range_structure": False,
                "min_range_atr_mult": 0.3,
                "max_range_atr_mult": 2.5,
            },
        }
        self.ob_radar_params = OBRadarLiveParams()
        self.ob_radar_params_version = 0
        self.ob_radar_engine = OBRadarLiveEngine(self.ob_radar_params)

    def start_stream(self, api) -> bool:
        if self.is_active:
            logger.info("RealTimeQuoteStreamer: Shioaji real-time stream already active.")
            return True
            
        self.api = api
        try:
            self.loop = asyncio.get_running_loop()
        except RuntimeError:
            self.loop = asyncio.get_event_loop()
        
        # 1. 預加載最近 1K 歷史數據以確保 SMC 指標可計算
        logger.info("RealTimeQuoteStreamer: Pre-loading 1K history data from DB...")
        try:
            conn = get_db_connection()
            # 載入最近 2500 筆 1K 數據 (約為 2 天完整交易日數據)
            query = "SELECT ts, Open as open, High as high, Low as low, Close as close, Volume as volume FROM futures1k WHERE code='TXFR1' ORDER BY ts DESC LIMIT 2500;"
            df_hist = pd.read_sql_query(query, conn)
            conn.close()
            
            if df_hist.empty:
                logger.error("RealTimeQuoteStreamer: No historical 1K data found in DB. Cannot init stream.")
                return False
                
            # 反轉使其按時間正序排列
            self.df_1k_real = df_hist.iloc[::-1].copy().reset_index(drop=True)
            self.df_1k_real['datetime'] = pd.to_datetime(self.df_1k_real['ts'])
            self.df_1k_real = self.df_1k_real.drop(columns=['ts'])
            self.df_1k_real['session'] = self.df_1k_real['datetime'].apply(get_session)
            # 保持緩衝區大小 (維持約 2 天長度)
            if len(self.df_1k_real) > 3000:
                self.df_1k_real = self.df_1k_real.iloc[-2500:].reset_index(drop=True)
            self._init_real_ob_radar_engine()
            logger.info(f"RealTimeQuoteStreamer: Preloaded {len(self.df_1k_real)} bars. Last timestamp: {self.df_1k_real['datetime'].iloc[-1]}")
        except Exception as e:
            logger.exception("RealTimeQuoteStreamer: Preload history failed")
            return False

        # 2. 啟動背景協程處理器與心跳監控
        self.queue = asyncio.Queue()
        self.worker_task = asyncio.create_task(self._process_ticks_worker())
        self.heartbeat_task = asyncio.create_task(self._heartbeat_monitor())
        
        # 3. 訂閱 Shioaji 台指期連續近月合約
        try:
            import shioaji as sj
            # 優先透過 TXF.TXFR1 取得近月，其次從 Futures.TXFR1 尋找
            if hasattr(api.Contracts.Futures, 'TXF') and hasattr(api.Contracts.Futures.TXF, 'TXFR1'):
                 contract = api.Contracts.Futures.TXF.TXFR1
            elif hasattr(api.Contracts.Futures, 'TXFR1'):
                 contract = getattr(api.Contracts.Futures, 'TXFR1')
            else:
                 contract = api.Contracts.Futures.TXF.TXFR1
        except Exception as e:
            logger.error(f"RealTimeQuoteStreamer: Contract TXFR1 lookup failed: {e}")
            if self.worker_task:
                 self.worker_task.cancel()
            if self.heartbeat_task:
                 self.heartbeat_task.cancel()
            return False
                
        self.subscribed_contract = contract
        
        # 4. 註冊回調與啟動行情訂閱
        try:
            api.quote.set_on_tick_fop_v1_callback(self.on_tick)
            api.quote.subscribe(contract, quote_type=sj.constant.QuoteType.Tick)
            self.is_active = True
            logger.info(f"RealTimeQuoteStreamer: Subscribed to {contract.code} tick stream successfully.")
            return True
        except Exception as e:
            logger.error(f"RealTimeQuoteStreamer: Shioaji subscribe failed: {e}")
            if self.worker_task:
                self.worker_task.cancel()
            if self.heartbeat_task:
                self.heartbeat_task.cancel()
            return False

    def _init_real_ob_radar_engine(self) -> None:
        try:
            if self.df_1k_real.empty:
                return
            cutoff_ts = pd.to_datetime(self.df_1k_real['datetime'].iloc[0])
            warmup = load_warmup_datasets(get_db_path(), "TXFR1", cutoff_ts)
            self.ob_radar_engine = OBRadarLiveEngine(
                params=OBRadarLiveParams(**vars(self.ob_radar_params)),
                warmup_datasets=warmup,
            )
            self._engine_params_version = self.ob_radar_params_version
        except Exception as e:
            logger.warning(f"RealTimeQuoteStreamer: init ob_radar_engine failed: {e}")

    def on_tick(self, exchange, tick):
        """
        Shioaji 背景執行緒觸發的 Callback。
        線程安全地將 Tick 數據投遞至協程 Queue。
        """
        if not self.is_active or not self.loop:
            return
            
        try:
            # 包裝 Tick 數據 (含完整量價與盤別屬性)
            tick_data = {
                "code": str(getattr(tick, 'code', 'TXFR1')),
                "datetime": tick.datetime,
                "close": float(tick.close),
                "volume": int(tick.volume),
                "total_volume": int(getattr(tick, 'total_volume', 0)),
                "tick_type": int(getattr(tick, 'tick_type', 0)),
                "bid_total": int(getattr(tick, 'bid_side_total_vol', 0)),
                "ask_total": int(getattr(tick, 'ask_side_total_vol', 0)),
            }
            # 線程安全遞送
            self.loop.call_soon_threadsafe(self.queue.put_nowait, tick_data)
        except Exception as e:
            logger.error(f"RealTimeQuoteStreamer Callback Error: {e}")

    async def _recover_kbars_gap(self, start_dt: datetime, end_dt: datetime) -> int:
        """
        向 Shioaji 伺服器查詢遺漏的 1K K棒數據並補齊記憶體與 SQLite。
        若查詢時段無成交 (或 API 回傳空)，則自動執行 forward-fill (補 0 量平價棒)。
        """
        if not self.api or not self.subscribed_contract or start_dt >= end_dt:
            return 0

        try:
            start_str = start_dt.strftime('%Y-%m-%d')
            end_str = end_dt.strftime('%Y-%m-%d')
            contract = self.subscribed_contract
            
            logger.info(f"🔍 [Gap Recovery] 向 Shioaji 查詢 K 棒數據 ({start_str} ~ {end_str}) 補齊中...")
            kbars = await asyncio.to_thread(self.api.kbars, contract=contract, start=start_str, end=end_str)
            
            df_new_bars = pd.DataFrame()
            if kbars and hasattr(kbars, 'ts') and len(kbars.ts) > 0:
                df_api = pd.DataFrame({
                    'ts': kbars.ts,
                    'open': kbars.Open,
                    'high': kbars.High,
                    'low': kbars.Low,
                    'close': kbars.Close,
                    'volume': kbars.Volume
                })
                df_api['datetime'] = pd.to_datetime(df_api['ts'], unit='ns')
                df_api['session'] = df_api['datetime'].apply(get_session)
                df_api['code'] = contract.code
                
                # 過濾出 > start_dt 且 <= end_dt 的區間
                df_filtered = df_api[(df_api['datetime'] > start_dt) & (df_api['datetime'] <= end_dt)].copy()
                if not df_filtered.empty:
                    df_new_bars = df_filtered

            # 檢查並補足零成交量等價棒 (Forward-fill missing minutes)
            curr_last_dt = start_dt
            missing_fill_rows = []
            ref_close = float(self.df_1k_real['close'].iloc[-1]) if not self.df_1k_real.empty else 0.0
            
            if not df_new_bars.empty:
                for _, row in df_new_bars.iterrows():
                    bar_dt = row['datetime']
                    mins_diff = int((bar_dt - curr_last_dt).total_seconds() // 60)
                    if mins_diff > 1:
                        for m in range(1, mins_diff):
                            fill_dt = curr_last_dt + timedelta(minutes=m)
                            missing_fill_rows.append({
                                'open': ref_close,
                                'high': ref_close,
                                'low': ref_close,
                                'close': ref_close,
                                'volume': 0,
                                'datetime': fill_dt,
                                'session': get_session(fill_dt),
                                'code': contract.code
                            })
                    ref_close = float(row['close'])
                    curr_last_dt = bar_dt
            else:
                mins_diff = int((end_dt - start_dt).total_seconds() // 60)
                if mins_diff > 0:
                    for m in range(1, mins_diff + 1):
                        fill_dt = start_dt + timedelta(minutes=m)
                        missing_fill_rows.append({
                            'open': ref_close,
                            'high': ref_close,
                            'low': ref_close,
                            'close': ref_close,
                            'volume': 0,
                            'datetime': fill_dt,
                            'session': get_session(fill_dt),
                            'code': contract.code
                        })

            if missing_fill_rows:
                df_fills = pd.DataFrame(missing_fill_rows)
                df_combined = pd.concat([df_new_bars, df_fills]).sort_values(by='datetime').drop_duplicates(subset=['datetime']).reset_index(drop=True)
            else:
                df_combined = df_new_bars
                
            if not df_combined.empty:
                df_combined_clean = df_combined[['open', 'high', 'low', 'close', 'volume', 'datetime', 'session']]
                self.df_1k_real = pd.concat([self.df_1k_real, df_combined_clean]).drop_duplicates(subset=['datetime']).sort_values(by='datetime').reset_index(drop=True)
                
                if len(self.df_1k_real) > 3000:
                    self.df_1k_real = self.df_1k_real.iloc[-2500:].reset_index(drop=True)
                    
                df_db_save = df_combined.copy()
                df_db_save['ts'] = df_db_save['datetime'].dt.strftime('%Y-%m-%d %H:%M:%S')
                df_db_save['code'] = contract.code
                await asyncio.to_thread(dfd.save_to_db, df_db_save, "futures1k", True)
                
                logger.info(f"🔄 [Gap Recovery] 成功回補 {len(df_combined)} 根 1K K線 (範圍: {start_dt} ~ {end_dt})")
                await manager.broadcast({
                    "type": "status",
                    "message": f"🔄 偵測到行情中斷，已向 Shioaji 伺服器補齊 {len(df_combined)} 根缺失 K 棒，數據已同步！"
                })
                return len(df_combined)
                
            return 0
        except Exception as e:
            logger.error(f"RealTimeQuoteStreamer: _recover_kbars_gap error: {e}")
            return 0

    async def _heartbeat_monitor(self):
        """
        心跳與斷線重連校準背景協程：
        每 30 秒檢查最後 Tick 時間，若在台指期交易時段內超過 60 秒無任何 Tick，
        主動向 Shioaji 伺服器發起 K 棒查詢與校對。
        """
        logger.info("RealTimeQuoteStreamer: Heartbeat monitor started.")
        try:
            while self.is_active:
                await asyncio.sleep(30)
                if not self.is_active or self.df_1k_real.empty:
                    continue
                    
                now = datetime.now()
                t = now.time()
                is_trading_hour = (
                    (t >= datetime.strptime("08:45", "%H:%M").time() and t <= datetime.strptime("13:45", "%H:%M").time()) or
                    (t >= datetime.strptime("15:00", "%H:%M").time() or t <= datetime.strptime("05:00", "%H:%M").time())
                )
                
                if is_trading_hour:
                    last_bar_dt = self.df_1k_real['datetime'].iloc[-1]
                    seconds_gap = (now - last_bar_dt).total_seconds()
                    if seconds_gap > 60:
                        logger.info(f"⚠️ [Heartbeat Monitor] 超過 60 秒未更新 (距離上一棒 {int(seconds_gap)} 秒)，執行 API 校準回補...")
                        recovered = await self._recover_kbars_gap(last_bar_dt, now)
                        if recovered > 0:
                            history_payload = await get_history_init_payload(self.df_1k_real, **self.orb_params)
                            await manager.broadcast(history_payload)
        except asyncio.CancelledError:
            logger.info("RealTimeQuoteStreamer: Heartbeat monitor cancelled.")
        except Exception as e:
            logger.exception(f"RealTimeQuoteStreamer: Heartbeat monitor crash: {e}")

    async def _process_ticks_worker(self):
        """
        消費協程：處理 Tick、拼接歷史 1K K線、聚合多週期並計算 SMC，最後廣播。
        """
        logger.info("RealTimeQuoteStreamer: Queue worker active.")
        try:
            while True:
                tick = await self.queue.get()
                try:
                    tick_dt = pd.to_datetime(tick['datetime'])
                    tick_close = tick['close']
                    tick_vol = tick['volume']
                    
                    last_idx = len(self.df_1k_real) - 1
                    last_bar_dt = self.df_1k_real.loc[last_idx, 'datetime']
                    
                    # 跨分鐘換棒與中斷檢測邏輯
                    tick_minute = tick_dt.replace(second=0, microsecond=0)
                    last_bar_minute = last_bar_dt.replace(second=0, microsecond=0)
                    
                    if tick_minute != last_bar_minute and tick_dt > last_bar_dt:
                        gap_seconds = (tick_minute - last_bar_minute).total_seconds()
                        if gap_seconds > 60:
                            logger.warning(f"⚠️ [Tick Gap Detected] 偵測到時間跨度中斷: {last_bar_minute} -> {tick_minute} ({int(gap_seconds)}秒)，啟動自動回補...")
                            await self._recover_kbars_gap(last_bar_minute, tick_minute - timedelta(minutes=1))
                            last_idx = len(self.df_1k_real) - 1
                            last_bar_dt = self.df_1k_real.loc[last_idx, 'datetime']
                            last_bar_minute = last_bar_dt.replace(second=0, microsecond=0)

                        # 新建一根 1K 蠟燭棒
                        new_row = pd.DataFrame([{
                            'open': tick_close,
                            'high': tick_close,
                            'low': tick_close,
                            'close': tick_close,
                            'volume': tick_vol,
                            'datetime': tick_minute,
                            'session': get_session(tick_minute)
                        }])
                        self.df_1k_real = pd.concat([self.df_1k_real, new_row]).reset_index(drop=True)
                        logger.info(f"🟢 [Real Live Stream] 跨越至新分鐘 K線: {tick_minute} | 價格: {tick_close}")
                        
                        # 保持緩衝區大小 (維持約 2 天長度)
                        if len(self.df_1k_real) > 3000:
                            self.df_1k_real = self.df_1k_real.iloc[-2500:].reset_index(drop=True)
                    else:
                        # 更新當前 1K 蠟燭棒
                        self.df_1k_real.loc[last_idx, 'close'] = tick_close
                        self.df_1k_real.loc[last_idx, 'high'] = max(self.df_1k_real.loc[last_idx, 'high'], tick_close)
                        self.df_1k_real.loc[last_idx, 'low'] = min(self.df_1k_real.loc[last_idx, 'low'], tick_close)
                        self.df_1k_real.loc[last_idx, 'volume'] += tick_vol

                    # --- 實時聚合多時區 ---
                    df_1k_res = self.df_1k_real.copy()
                    df_1k_res.index = pd.to_datetime(df_1k_res['datetime'])
                    df_1k_res.index.name = 'ts_datetime'
                    df_1k_res['code'] = 'TXFR1'
                    df_1k_res['ts_datetime'] = df_1k_res.index
                    
                    df_5k_curr = dfd.aggregate_kbars(df_1k_res, "5min")
                    df_5k_curr['datetime'] = pd.to_datetime(df_5k_curr['ts'])
                    
                    df_15k_curr = dfd.aggregate_kbars(df_1k_res, "15min")
                    df_15k_curr['datetime'] = pd.to_datetime(df_15k_curr['ts'])
                    
                    df_60k_curr = dfd.resample_60k(df_1k_res)
                    df_60k_curr['datetime'] = pd.to_datetime(df_60k_curr['ts'])
                    
                    # --- 動態計算多時區 SMC 技術指標 ---
                    df_5k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_5k_curr)
                    df_15k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_15k_curr)
                    
                    df_1k_clean = self.df_1k_real.copy()
                    df_1k_clean['code'] = 'TXFR1'
                    df_merged_1k = tb.TaiwanFuturesSMCEngine.align_and_merge_timeframes(df_1k_clean, df_5k_analyzed)
                    
                    latest_1k_merged = df_merged_1k.iloc[-1]
                    latest_1k_bar = self.df_1k_real.iloc[-1].to_dict()
                    latest_1k_bar['datetime'] = str(latest_1k_bar['datetime'])
                    
                    # 1K Overlays
                    smc_1k = {
                        "choch_bullish": bool(latest_1k_merged.get('ltf_choch_bullish', False)),
                        "choch_bearish": bool(latest_1k_merged.get('ltf_choch_bearish', False)),
                        "choch_price": float(latest_1k_merged.get('last_pivot_h', latest_1k_merged['high'])) if latest_1k_merged.get('ltf_choch_bullish', False) else (float(latest_1k_merged.get('last_pivot_l', latest_1k_merged['low'])) if latest_1k_merged.get('ltf_choch_bearish', False) else None),
                        "fvg_bullish": bool(latest_1k_merged.get('ltf_fvg_bullish', False)),
                        "fvg_bearish": bool(latest_1k_merged.get('ltf_fvg_bearish', False)),
                        "fvg_top": float(latest_1k_merged['ltf_fvg_bull_top']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bull_top')) else (float(latest_1k_merged['ltf_fvg_bear_top']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bear_top')) else None),
                        "fvg_bottom": float(latest_1k_merged['ltf_fvg_bull_bottom']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bull_bottom')) else (float(latest_1k_merged['ltf_fvg_bear_bottom']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bear_bottom')) else None)
                    }
                    
                    # 5K Overlays
                    latest_5k = df_5k_analyzed.iloc[-1]
                    smc_5k = {
                        "sweep_low": bool(latest_5k.get('sweep_low', False)),
                        "sweep_high": bool(latest_5k.get('sweep_high', False)),
                        "ob_bullish_top": float(latest_5k['ob_bullish_top']) if not pd.isna(latest_5k.get('ob_bullish_top')) else None,
                        "ob_bullish_bottom": float(latest_5k['ob_bullish_bottom']) if not pd.isna(latest_5k.get('ob_bullish_bottom')) else None,
                        "ob_bearish_top": float(latest_5k['ob_bearish_top']) if not pd.isna(latest_5k.get('ob_bearish_top')) else None,
                        "ob_bearish_bottom": float(latest_5k['ob_bearish_bottom']) if not pd.isna(latest_5k.get('ob_bearish_bottom')) else None
                    }
                    
                    # 15K Overlays
                    latest_15k = df_15k_analyzed.iloc[-1]
                    smc_15k = {
                        "ob_bullish_top": float(latest_15k['ob_bullish_top']) if not pd.isna(latest_15k.get('ob_bullish_top')) else None,
                        "ob_bullish_bottom": float(latest_15k['ob_bullish_bottom']) if not pd.isna(latest_15k.get('ob_bullish_bottom')) else None,
                        "ob_bearish_top": float(latest_15k['ob_bearish_top']) if not pd.isna(latest_15k.get('ob_bearish_top')) else None,
                        "ob_bearish_bottom": float(latest_15k['ob_bearish_bottom']) if not pd.isna(latest_15k.get('ob_bearish_bottom')) else None
                    }
                    
                    # 60K Overlays
                    latest_60k = df_60k_curr.iloc[-1]
                    smc_60k = {
                        "pdh": float(latest_5k['pdh']) if not pd.isna(latest_5k.get('pdh')) else None,
                        "pdl": float(latest_5k['pdl']) if not pd.isna(latest_5k.get('pdl')) else None
                    }
                    
                    # 計算實時 ORB 狀態 (實盤最後一根 1K 正在形成)
                    orb_status = _call_realtime_orb_status(df_1k_clean, self.orb_params, is_forming_last_bar=True)

                    # 計算實時 OB 雷達狀態
                    if getattr(self, "_engine_params_version", -1) != self.ob_radar_params_version:
                        self.ob_radar_engine.update_params(vars(self.ob_radar_params))
                        self._engine_params_version = self.ob_radar_params_version
                    ob_radar_status = self.ob_radar_engine.evaluate(
                        df_5k_curr,
                        df_15k_curr,
                        df_60k_curr,
                        current_price=float(tick_close),
                        current_ts=tick_dt,
                        is_history_init=False,
                        pdh=smc_60k.get("pdh"),
                        pdl=smc_60k.get("pdl"),
                    )
                    
                    payload = {
                        "type": "live_tick",
                        "tick": {
                            "time": tick_dt.strftime('%H:%M:%S'),
                            "datetime": str(tick_dt.strftime('%Y-%m-%d %H:%M:%S')),
                            "code": tick.get("code", "TXFR1"),
                            "price": tick_close,
                            "volume": tick_vol,
                            "total_volume": tick.get("total_volume", 0),
                            "tick_type": tick.get("tick_type", 0),
                            "bid_total": tick.get("bid_total", 0),
                            "ask_total": tick.get("ask_total", 0)
                        },
                        "candles": {
                            "1k": {
                                "time": str(self.df_1k_real.loc[last_idx, 'datetime'].strftime('%Y-%m-%d %H:%M:%S')),
                                "open": float(latest_1k_bar['open']),
                                "high": float(latest_1k_bar['high']),
                                "low": float(latest_1k_bar['low']),
                                "close": float(latest_1k_bar['close']),
                                "volume": int(latest_1k_bar['volume']),
                                "smc": smc_1k
                            },
                            "5k": {
                                "time": str(latest_5k['ts']),
                                "open": float(latest_5k['open']),
                                "high": float(latest_5k['high']),
                                "low": float(latest_5k['low']),
                                "close": float(latest_5k['close']),
                                "volume": int(latest_5k['volume']),
                                "smc": smc_5k
                            },
                            "15k": {
                                "time": str(latest_15k['ts']),
                                "open": float(latest_15k['open']),
                                "high": float(latest_15k['high']),
                                "low": float(latest_15k['low']),
                                "close": float(latest_15k['close']),
                                "volume": int(latest_15k['volume']),
                                "smc": smc_15k
                            },
                            "60k": {
                                "time": str(latest_60k['ts']),
                                "open": float(latest_60k['open']),
                                "high": float(latest_60k['high']),
                                "low": float(latest_60k['low']),
                                "close": float(latest_60k['close']),
                                "volume": int(latest_60k['volume']),
                                "smc": smc_60k
                            }
                        },
                        "orb": orb_status,
                        "ob_radar": ob_radar_status
                    }
                    
                    # 廣播實時 Tick 與指標包給前端 TV 圖表
                    await manager.broadcast(payload)
                except Exception as e:
                    logger.error(f"RealTimeQuoteStreamer Error processing single tick: {e}")
                finally:
                    self.queue.task_done()
        except asyncio.CancelledError:
            logger.info("RealTimeQuoteStreamer: Consumer task was cancelled.")
        except Exception as e:
            logger.exception("RealTimeQuoteStreamer: Worker task crash")

    def stop_stream(self):
        if not self.is_active:
            return
            
        logger.info("RealTimeQuoteStreamer: Stopping and unsubscribing Shioaji stream...")
        try:
            import shioaji as sj
            if self.api and self.subscribed_contract:
                self.api.quote.unsubscribe(self.subscribed_contract, quote_type=sj.constant.QuoteType.Tick)
        except Exception as e:
            logger.error(f"RealTimeQuoteStreamer: Error unsubscribing: {e}")
            
        if self.worker_task:
            self.worker_task.cancel()
            self.worker_task = None
            
        if self.heartbeat_task:
            self.heartbeat_task.cancel()
            self.heartbeat_task = None
            
        self.is_active = False
        logger.info("RealTimeQuoteStreamer: Stream stopped successfully.")

real_time_streamer = RealTimeQuoteStreamer()

async def get_history_init_payload(
    df_1k_base: pd.DataFrame,
    orb_probe_minutes=15,
    orb_breakout_ticks=5,
    momentum_threshold=0.0005,
    vol_spike_ratio=1.5,
    orb_atr_period=14,
    orb_atr_multiplier=1.5,
    ob_radar_engine: Optional[OBRadarLiveEngine] = None,
    include_warmup_htf: bool = False,
    **_extra,
) -> dict:
    """
    將預加載的歷史 1K K線進行多時區聚合與全量 SMC / OB 雷達指標計算，
    清洗 NaN 數值為 None (null)，包裝成 history_init 封包返回給前端。
    """
    try:
        if df_1k_base.empty:
            return {}

        # 1. 準備聚合的 1K 數據
        df_1k_res = df_1k_base.copy()
        if 'session' not in df_1k_res.columns:
            df_1k_res['session'] = df_1k_res['datetime'].apply(get_session)
            
        df_1k_res.index = pd.to_datetime(df_1k_res['datetime'])
        df_1k_res.index.name = 'ts_datetime'
        df_1k_res['code'] = 'TXFR1'
        df_1k_res['ts_datetime'] = df_1k_res.index
        
        # 2. 多週期聚合
        df_5k = dfd.aggregate_kbars(df_1k_res, "5min")
        df_5k['datetime'] = pd.to_datetime(df_5k['ts'])
        
        df_15k = dfd.aggregate_kbars(df_1k_res, "15min")
        df_15k['datetime'] = pd.to_datetime(df_15k['ts'])
        
        df_60k = dfd.resample_60k(df_1k_res)
        df_60k['datetime'] = pd.to_datetime(df_60k['ts'])

        # 準備 OB 雷達引擎與暖機資料
        if ob_radar_engine is None:
            cutoff_ts = pd.to_datetime(df_1k_base['datetime'].iloc[0])
            warmup = load_warmup_datasets(get_db_path(), "TXFR1", cutoff_ts)
            ob_radar_engine = OBRadarLiveEngine(
                params=OBRadarLiveParams(**vars(real_time_streamer.ob_radar_params)),
                warmup_datasets=warmup,
            )

        if include_warmup_htf and ob_radar_engine.warmup:
            w5 = ob_radar_engine.warmup.get("5k")
            if w5 is not None and not w5.empty:
                w5_sub = w5.tail(80).copy()
                w5_sub["ts"] = w5_sub["datetime"].dt.strftime("%Y-%m-%d %H:%M:%S")
                df_5k = pd.concat([w5_sub[["ts", "open", "high", "low", "close", "volume", "datetime"]], df_5k], ignore_index=True).drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime").reset_index(drop=True)
            w15 = ob_radar_engine.warmup.get("15k")
            if w15 is not None and not w15.empty:
                w15_sub = w15.tail(50).copy()
                w15_sub["ts"] = w15_sub["datetime"].dt.strftime("%Y-%m-%d %H:%M:%S")
                df_15k = pd.concat([w15_sub[["ts", "open", "high", "low", "close", "volume", "datetime"]], df_15k], ignore_index=True).drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime").reset_index(drop=True)
            w60 = ob_radar_engine.warmup.get("60k")
            if w60 is not None and not w60.empty:
                w60_sub = w60.tail(40).copy()
                w60_sub["ts"] = w60_sub["datetime"].dt.strftime("%Y-%m-%d %H:%M:%S")
                df_60k = pd.concat([w60_sub[["ts", "open", "high", "low", "close", "volume", "datetime"]], df_60k], ignore_index=True).drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime").reset_index(drop=True)
        
        # 3. 全量計算各週期 SMC 指標
        df_5k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_5k)
        df_15k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_15k)
        
        df_1k_clean = df_1k_base.copy()
        df_1k_clean['code'] = 'TXFR1'
        df_merged_1k = tb.TaiwanFuturesSMCEngine.align_and_merge_timeframes(df_1k_clean, df_5k_analyzed)
        
        # 4. 包裝並清洗數據
        def clean_val(v):
            return None if pd.isna(v) else float(v)
            
        def clean_bool(v):
            return False if pd.isna(v) else bool(v)

        # 1K 歷史數據列表
        hist_1k = []
        for _, row in df_merged_1k.iterrows():
            choch_price = None
            if row.get('ltf_choch_bullish', False):
                choch_price = clean_val(row.get('last_pivot_h'))
            elif row.get('ltf_choch_bearish', False):
                choch_price = clean_val(row.get('last_pivot_l'))
                
            hist_1k.append({
                "time": str(row['datetime']),
                "open": float(row['open']),
                "high": float(row['high']),
                "low": float(row['low']),
                "close": float(row['close']),
                "volume": int(row['volume']),
                "smc": {
                    "choch_bullish": clean_bool(row.get('ltf_choch_bullish')),
                    "choch_bearish": clean_bool(row.get('ltf_choch_bearish')),
                    "choch_price": choch_price,
                    "fvg_bullish": clean_bool(row.get('ltf_fvg_bullish')),
                    "fvg_bearish": clean_bool(row.get('ltf_fvg_bearish')),
                    "fvg_top": clean_val(row.get('ltf_fvg_bull_top')) if clean_bool(row.get('ltf_fvg_bullish')) else (clean_val(row.get('ltf_fvg_bear_top')) if clean_bool(row.get('ltf_fvg_bearish')) else None),
                    "fvg_bottom": clean_val(row.get('ltf_fvg_bull_bottom')) if clean_bool(row.get('ltf_fvg_bullish')) else (clean_val(row.get('ltf_fvg_bear_bottom')) if clean_bool(row.get('ltf_fvg_bearish')) else None),
                }
            })

        # 5K 歷史數據列表
        hist_5k = []
        for _, row in df_5k_analyzed.iterrows():
            hist_5k.append({
                "time": str(row['ts']),
                "open": float(row['open']),
                "high": float(row['high']),
                "low": float(row['low']),
                "close": float(row['close']),
                "volume": int(row['volume']),
                "smc": {
                    "sweep_low": clean_bool(row.get('sweep_low')),
                    "sweep_high": clean_bool(row.get('sweep_high')),
                    "ob_bullish_top": clean_val(row.get('ob_bullish_top')),
                    "ob_bullish_bottom": clean_val(row.get('ob_bullish_bottom')),
                    "ob_bearish_top": clean_val(row.get('ob_bearish_top')),
                    "ob_bearish_bottom": clean_val(row.get('ob_bearish_bottom')),
                }
            })

        # 15K 歷史數據列表
        hist_15k = []
        for _, row in df_15k_analyzed.iterrows():
            hist_15k.append({
                "time": str(row['ts']),
                "open": float(row['open']),
                "high": float(row['high']),
                "low": float(row['low']),
                "close": float(row['close']),
                "volume": int(row['volume']),
                "smc": {
                    "ob_bullish_top": clean_val(row.get('ob_bullish_top')),
                    "ob_bullish_bottom": clean_val(row.get('ob_bullish_bottom')),
                    "ob_bearish_top": clean_val(row.get('ob_bearish_top')),
                    "ob_bearish_bottom": clean_val(row.get('ob_bearish_bottom')),
                }
            })

        # 60K 歷史數據列表
        hist_60k = []
        pdh_val = None
        pdl_val = None
        if not df_5k_analyzed.empty:
            latest_5k = df_5k_analyzed.iloc[-1]
            pdh_val = clean_val(latest_5k.get('pdh'))
            pdl_val = clean_val(latest_5k.get('pdl'))
        
        for _, row in df_60k.iterrows():
            hist_60k.append({
                "time": str(row['ts']),
                "open": float(row['open']),
                "high": float(row['high']),
                "low": float(row['low']),
                "close": float(row['close']),
                "volume": int(row['volume']),
                "smc": {
                    "pdh": pdh_val,
                    "pdl": pdl_val
                }
            })

        # 5. 計算歷史 ORB 區間線與盤別重置 VWAP
        orb_history = tb.get_historical_orb_ranges(
            df_1k_res, 
            orb_probe_minutes=orb_probe_minutes, 
            orb_breakout_ticks=orb_breakout_ticks
        )
        vwap_history = tb.get_historical_vwap_series(df_1k_res)
        orb_init = _call_realtime_orb_status(df_1k_res, real_time_streamer.orb_params, is_forming_last_bar=False)

        # 6. 計算歷史 OB 觸及即時雷達狀態
        latest_price = float(df_1k_base['close'].iloc[-1])
        latest_ts = pd.to_datetime(df_1k_base['datetime'].iloc[-1])
        ob_radar_payload = ob_radar_engine.evaluate(
            df_5k,
            df_15k,
            df_60k,
            current_price=latest_price,
            current_ts=latest_ts,
            is_history_init=True,
            pdh=pdh_val,
            pdl=pdl_val,
        )

        return {
            "type": "history_init",
            "data": {
                "1k": hist_1k,
                "5k": hist_5k,
                "15k": hist_15k,
                "60k": hist_60k
            },
            "orb_history": orb_history,
            "vwap_history": vwap_history,
            "orb_init": orb_init,
            "ob_radar": ob_radar_payload,
        }
    except Exception as e:
        logger.exception("Error generating history init payload")
        return {}

async def replay_simulator_worker(date_str: str, speed_seconds: float):
    """
    從資料庫讀取指定日期 (YYYY-MM-DD) 的 1K 數據，
    並以 speed_seconds (秒/K棒) 速度模擬重播生長，
    每步動態聚合 5K, 15K, 60K，重算 SMC 指標並廣播給前端。
    """
    try:
        logger.info(f"Replay worker started for {date_str} at speed {speed_seconds}s/bar")
        
        conn = get_db_connection()
        query = f"SELECT ts, Open as open, High as high, Low as low, Close as close, Volume as volume FROM futures1k WHERE code='TXFR1' AND ts >= '{date_str} 00:00:00' AND ts <= '{date_str} 23:59:59' ORDER BY ts;"
        df_1k_all = pd.read_sql_query(query, conn)
        conn.close()
        
        if df_1k_all.empty:
            logger.warning(f"No 1K data found in DB for date: {date_str}")
            await manager.broadcast({
                "type": "error",
                "message": f"所選日期 {date_str} 無行情數據，無法啟動重播。"
            })
            return
            
        logger.info(f"Loaded {len(df_1k_all)} 1K bars for replay on {date_str}")
        
        df_1k_all['datetime'] = pd.to_datetime(df_1k_all['ts'])
        df_1k_all['session'] = df_1k_all['datetime'].apply(get_session)
        start_idx = min(30, len(df_1k_all))

        cutoff_ts = pd.to_datetime(df_1k_all['datetime'].iloc[0])
        warmup = load_warmup_datasets(get_db_path(), "TXFR1", cutoff_ts)
        replay_ob_engine = OBRadarLiveEngine(
            params=OBRadarLiveParams(**vars(real_time_streamer.ob_radar_params)),
            warmup_datasets=warmup,
        )
        engine_params_version = real_time_streamer.ob_radar_params_version

        init_df_1k = df_1k_all.iloc[:start_idx].copy()
        init_payload = await get_history_init_payload(
            init_df_1k,
            **real_time_streamer.orb_params,
            ob_radar_engine=replay_ob_engine,
            include_warmup_htf=True,
        )
        if init_payload:
            await manager.broadcast(init_payload)
        
        for k in range(start_idx, len(df_1k_all) + 1):
            df_1k_curr = df_1k_all.iloc[:k].copy()
            latest_1k_bar = df_1k_curr.iloc[-1].to_dict()
            latest_1k_bar['datetime'] = str(latest_1k_bar['datetime'])
            
            # --- 實時聚合多週期 ---
            df_1k_res = df_1k_curr.copy()
            df_1k_res.index = pd.to_datetime(df_1k_res['datetime'])
            df_1k_res.index.name = 'ts_datetime'
            df_1k_res['code'] = 'TXFR1'
            df_1k_res['ts_datetime'] = df_1k_res.index
            
            df_5k_curr = dfd.aggregate_kbars(df_1k_res, "5min")
            df_5k_curr['datetime'] = pd.to_datetime(df_5k_curr['ts'])
            
            df_15k_curr = dfd.aggregate_kbars(df_1k_res, "15min")
            df_15k_curr['datetime'] = pd.to_datetime(df_15k_curr['ts'])
            
            df_60k_curr = dfd.resample_60k(df_1k_res)
            df_60k_curr['datetime'] = pd.to_datetime(df_60k_curr['ts'])
            
            # --- 動態計算各週期 SMC 指標 ---
            df_5k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_5k_curr)
            df_15k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_15k_curr)
            
            df_1k_clean = df_1k_curr.drop(columns=['ts']).rename(columns={'datetime': 'datetime'})
            df_1k_clean['code'] = 'TXFR1'
            df_merged_1k = tb.TaiwanFuturesSMCEngine.align_and_merge_timeframes(df_1k_clean, df_5k_analyzed)
            
            latest_1k_merged = df_merged_1k.iloc[-1]
            
            # 1K Overlays
            smc_1k = {
                "choch_bullish": bool(latest_1k_merged.get('ltf_choch_bullish', False)),
                "choch_bearish": bool(latest_1k_merged.get('ltf_choch_bearish', False)),
                "choch_price": float(latest_1k_merged.get('last_pivot_h', latest_1k_merged['high'])) if latest_1k_merged.get('ltf_choch_bullish', False) else (float(latest_1k_merged.get('last_pivot_l', latest_1k_merged['low'])) if latest_1k_merged.get('ltf_choch_bearish', False) else None),
                "fvg_bullish": bool(latest_1k_merged.get('ltf_fvg_bullish', False)),
                "fvg_bearish": bool(latest_1k_merged.get('ltf_fvg_bearish', False)),
                "fvg_top": float(latest_1k_merged['ltf_fvg_bull_top']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bull_top')) else (float(latest_1k_merged['ltf_fvg_bear_top']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bear_top')) else None),
                "fvg_bottom": float(latest_1k_merged['ltf_fvg_bull_bottom']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bull_bottom')) else (float(latest_1k_merged['ltf_fvg_bear_bottom']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bear_bottom')) else None)
            }
            
            # 2. 5K Overlays
            latest_5k = df_5k_analyzed.iloc[-1]
            smc_5k = {
                "sweep_low": bool(latest_5k.get('sweep_low', False)),
                "sweep_high": bool(latest_5k.get('sweep_high', False)),
                "ob_bullish_top": float(latest_5k['ob_bullish_top']) if not pd.isna(latest_5k.get('ob_bullish_top')) else None,
                "ob_bullish_bottom": float(latest_5k['ob_bullish_bottom']) if not pd.isna(latest_5k.get('ob_bullish_bottom')) else None,
                "ob_bearish_top": float(latest_5k['ob_bearish_top']) if not pd.isna(latest_5k.get('ob_bearish_top')) else None,
                "ob_bearish_bottom": float(latest_5k['ob_bearish_bottom']) if not pd.isna(latest_5k.get('ob_bearish_bottom')) else None
            }
            
            # 3. 15K Overlays
            latest_15k = df_15k_analyzed.iloc[-1]
            smc_15k = {
                "ob_bullish_top": float(latest_15k['ob_bullish_top']) if not pd.isna(latest_15k.get('ob_bullish_top')) else None,
                "ob_bullish_bottom": float(latest_15k['ob_bullish_bottom']) if not pd.isna(latest_15k.get('ob_bullish_bottom')) else None,
                "ob_bearish_top": float(latest_15k['ob_bearish_top']) if not pd.isna(latest_15k.get('ob_bearish_top')) else None,
                "ob_bearish_bottom": float(latest_15k['ob_bearish_bottom']) if not pd.isna(latest_15k.get('ob_bearish_bottom')) else None
            }
            
            # 4. 60K Overlays
            latest_60k = df_60k_curr.iloc[-1]
            smc_60k = {
                "pdh": float(latest_5k['pdh']) if not pd.isna(latest_5k.get('pdh')) else None,
                "pdl": float(latest_5k['pdl']) if not pd.isna(latest_5k.get('pdl')) else None
            }
            
            # 計算重播時的實時 ORB 狀態 (重播每步為已收盤 1K 棒)
            orb_status = _call_realtime_orb_status(df_1k_curr, real_time_streamer.orb_params, is_forming_last_bar=False)

            # 計算重播時的實時 OB 雷達狀態
            if engine_params_version != real_time_streamer.ob_radar_params_version:
                replay_ob_engine.update_params(vars(real_time_streamer.ob_radar_params))
                engine_params_version = real_time_streamer.ob_radar_params_version
            ob_radar_status = replay_ob_engine.evaluate(
                df_5k_curr,
                df_15k_curr,
                df_60k_curr,
                current_price=float(latest_1k_bar['close']),
                current_ts=pd.to_datetime(latest_1k_bar['ts']),
                is_history_init=False,
                pdh=smc_60k.get("pdh"),
                pdl=smc_60k.get("pdl"),
            )
            
            prev_close = df_1k_all.iloc[k-2]['close'] if k >= 2 else float(latest_1k_bar['open'])
            tick_type = 1 if float(latest_1k_bar['close']) >= prev_close else 2
            
            payload = {
                "type": "replay_tick",
                "index": k,
                "total": len(df_1k_all),
                "tick": {
                    "time": pd.to_datetime(latest_1k_bar['ts']).strftime('%H:%M:%S'),
                    "datetime": str(latest_1k_bar['ts']),
                    "code": "TXFR1",
                    "price": float(latest_1k_bar['close']),
                    "volume": int(latest_1k_bar['volume']),
                    "total_volume": int(df_1k_curr['volume'].sum()),
                    "tick_type": tick_type,
                    "bid_total": 0,
                    "ask_total": 0
                },
                "candles": {
                    "1k": {
                        "time": str(latest_1k_bar['ts']),
                        "open": float(latest_1k_bar['open']),
                        "high": float(latest_1k_bar['high']),
                        "low": float(latest_1k_bar['low']),
                        "close": float(latest_1k_bar['close']),
                        "volume": int(latest_1k_bar['volume']),
                        "smc": smc_1k
                    },
                    "5k": {
                        "time": str(latest_5k['ts']),
                        "open": float(latest_5k['open']),
                        "high": float(latest_5k['high']),
                        "low": float(latest_5k['low']),
                        "close": float(latest_5k['close']),
                        "volume": int(latest_5k['volume']),
                        "smc": smc_5k
                    },
                    "15k": {
                        "time": str(latest_15k['ts']),
                        "open": float(latest_15k['open']),
                        "high": float(latest_15k['high']),
                        "low": float(latest_15k['low']),
                        "close": float(latest_15k['close']),
                        "volume": int(latest_15k['volume']),
                        "smc": smc_15k
                    },
                    "60k": {
                        "time": str(latest_60k['ts']),
                        "open": float(latest_60k['open']),
                        "high": float(latest_60k['high']),
                        "low": float(latest_60k['low']),
                        "close": float(latest_60k['close']),
                        "volume": int(latest_60k['volume']),
                        "smc": smc_60k
                    }
                },
                "orb": orb_status,
                "ob_radar": ob_radar_status
            }
            
            await manager.broadcast(payload)
            await asyncio.sleep(speed_seconds)
            
        await manager.broadcast({
            "type": "status",
            "message": "重播播放完畢。"
        })
        logger.info("Replay worker finished successfully.")
    except asyncio.CancelledError:
        logger.info("Replay worker task was cancelled.")
    except Exception as e:
        logger.exception("Replay worker encountered an error")
        await manager.broadcast({
            "type": "error",
            "message": f"重播執行出錯: {str(e)}"
        })

async def simulated_live_ticks_worker():
    """
    載入最近的歷史行情，並以隨機 Tick 模式模擬 K棒實時上下跳動與收盤，
    每秒更新當前 1K 棒，動態聚合 5K, 15K, 60K 並進行即時 SMC 指標廣播。
    """
    try:
        logger.info("Simulated live ticks worker started.")
        conn = get_db_connection()
        # 載入最近 2500 筆 1K 數據 (約為 2 天完整交易日數據)
        query = "SELECT ts, Open as open, High as high, Low as low, Close as close, Volume as volume FROM futures1k WHERE code='TXFR1' ORDER BY ts DESC LIMIT 2500;"
        df_1k_recent = pd.read_sql_query(query, conn)
        conn.close()
        
        if df_1k_recent.empty:
            await manager.broadcast({"type": "error", "message": "無歷史基礎數據，無法啟動模擬實時。"})
            return
            
        df_1k_recent = df_1k_recent.iloc[::-1].copy()
        df_1k_recent['datetime'] = pd.to_datetime(df_1k_recent['ts'])
        df_1k_recent = df_1k_recent.drop(columns=['ts'])
        df_1k_recent['session'] = df_1k_recent['datetime'].apply(get_session)
        
        import random
        
        cutoff_ts = pd.to_datetime(df_1k_recent['datetime'].iloc[0])
        warmup = load_warmup_datasets(get_db_path(), "TXFR1", cutoff_ts)
        sim_ob_engine = OBRadarLiveEngine(
            params=OBRadarLiveParams(**vars(real_time_streamer.ob_radar_params)),
            warmup_datasets=warmup,
        )
        engine_params_version = real_time_streamer.ob_radar_params_version
        sim_seeded = False

        last_real_minute = datetime.now().minute
        
        while True:
            now_dt = datetime.now()
            last_bar_dt = df_1k_recent['datetime'].iloc[-1]
            
            if now_dt.minute != last_real_minute:
                last_real_minute = now_dt.minute
                new_dt = last_bar_dt + timedelta(minutes=1)
                last_close = df_1k_recent['close'].iloc[-1]
                new_row = pd.DataFrame([{
                    'open': last_close,
                    'high': last_close,
                    'low': last_close,
                    'close': last_close,
                    'volume': 0,
                    'datetime': new_dt,
                    'session': get_session(new_dt)
                }])
                df_1k_recent = pd.concat([df_1k_recent, new_row]).reset_index(drop=True)
                # 保持緩衝區大小 (維持約 2 天長度)
                if len(df_1k_recent) > 3000:
                    df_1k_recent = df_1k_recent.iloc[-2500:].reset_index(drop=True)
                
            last_idx = len(df_1k_recent) - 1
            curr_close = df_1k_recent.loc[last_idx, 'close']
            change = random.choice([-2, -1, 0, 1, 2, -3, 3])
            new_close = curr_close + change
            
            df_1k_recent.loc[last_idx, 'close'] = new_close
            df_1k_recent.loc[last_idx, 'high'] = max(df_1k_recent.loc[last_idx, 'high'], new_close)
            df_1k_recent.loc[last_idx, 'low'] = min(df_1k_recent.loc[last_idx, 'low'], new_close)
            df_1k_recent.loc[last_idx, 'volume'] += random.randint(5, 50)
            
            # --- 聚合計算 ---
            df_1k_res = df_1k_recent.copy()
            df_1k_res.index = pd.to_datetime(df_1k_res['datetime'])
            df_1k_res.index.name = 'ts_datetime'
            df_1k_res['code'] = 'TXFR1'
            df_1k_res['ts_datetime'] = df_1k_res.index
            
            df_5k_curr = dfd.aggregate_kbars(df_1k_res, "5min")
            df_5k_curr['datetime'] = pd.to_datetime(df_5k_curr['ts'])
            
            df_15k_curr = dfd.aggregate_kbars(df_1k_res, "15min")
            df_15k_curr['datetime'] = pd.to_datetime(df_15k_curr['ts'])
            
            df_60k_curr = dfd.resample_60k(df_1k_res)
            df_60k_curr['datetime'] = pd.to_datetime(df_60k_curr['ts'])
            
            df_5k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_5k_curr)
            df_15k_analyzed = tb.TaiwanFuturesSMCEngine.calculate_smc_htf_5k(df_15k_curr)
            
            df_1k_clean = df_1k_recent.copy()
            df_1k_clean['code'] = 'TXFR1'
            df_merged_1k = tb.TaiwanFuturesSMCEngine.align_and_merge_timeframes(df_1k_clean, df_5k_analyzed)
            
            latest_1k_merged = df_merged_1k.iloc[-1]
            latest_1k_bar = df_1k_recent.iloc[-1].to_dict()
            latest_1k_bar['datetime'] = str(latest_1k_bar['datetime'])
            
            smc_1k = {
                "choch_bullish": bool(latest_1k_merged.get('ltf_choch_bullish', False)),
                "choch_bearish": bool(latest_1k_merged.get('ltf_choch_bearish', False)),
                "choch_price": float(latest_1k_merged.get('last_pivot_h', latest_1k_merged['high'])) if latest_1k_merged.get('ltf_choch_bullish', False) else (float(latest_1k_merged.get('last_pivot_l', latest_1k_merged['low'])) if latest_1k_merged.get('ltf_choch_bearish', False) else None),
                "fvg_bullish": bool(latest_1k_merged.get('ltf_fvg_bullish', False)),
                "fvg_bearish": bool(latest_1k_merged.get('ltf_fvg_bearish', False)),
                "fvg_top": float(latest_1k_merged['ltf_fvg_bull_top']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bull_top')) else (float(latest_1k_merged['ltf_fvg_bear_top']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bear_top')) else None),
                "fvg_bottom": float(latest_1k_merged['ltf_fvg_bull_bottom']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bull_bottom')) else (float(latest_1k_merged['ltf_fvg_bear_bottom']) if not pd.isna(latest_1k_merged.get('ltf_fvg_bear_bottom')) else None)
            }
            
            latest_5k = df_5k_analyzed.iloc[-1]
            smc_5k = {
                "sweep_low": bool(latest_5k.get('sweep_low', False)),
                "sweep_high": bool(latest_5k.get('sweep_high', False)),
                "ob_bullish_top": float(latest_5k['ob_bullish_top']) if not pd.isna(latest_5k.get('ob_bullish_top')) else None,
                "ob_bullish_bottom": float(latest_5k['ob_bullish_bottom']) if not pd.isna(latest_5k.get('ob_bullish_bottom')) else None,
                "ob_bearish_top": float(latest_5k['ob_bearish_top']) if not pd.isna(latest_5k.get('ob_bearish_top')) else None,
                "ob_bearish_bottom": float(latest_5k['ob_bearish_bottom']) if not pd.isna(latest_5k.get('ob_bearish_bottom')) else None
            }
            
            latest_15k = df_15k_analyzed.iloc[-1]
            smc_15k = {
                "ob_bullish_top": float(latest_15k['ob_bullish_top']) if not pd.isna(latest_15k.get('ob_bullish_top')) else None,
                "ob_bullish_bottom": float(latest_15k['ob_bullish_bottom']) if not pd.isna(latest_15k.get('ob_bullish_bottom')) else None,
                "ob_bearish_top": float(latest_15k['ob_bearish_top']) if not pd.isna(latest_15k.get('ob_bearish_top')) else None,
                "ob_bearish_bottom": float(latest_15k['ob_bearish_bottom']) if not pd.isna(latest_15k.get('ob_bearish_bottom')) else None
            }
            
            latest_60k = df_60k_curr.iloc[-1]
            smc_60k = {
                "pdh": float(latest_5k['pdh']) if not pd.isna(latest_5k.get('pdh')) else None,
                "pdl": float(latest_5k['pdl']) if not pd.isna(latest_5k.get('pdl')) else None
            }
            
            # 計算模擬實時時的 ORB 狀態 (最後一根 1K 正在動態跳動)
            orb_status = _call_realtime_orb_status(df_1k_recent, real_time_streamer.orb_params, is_forming_last_bar=True)

            # 計算模擬實時時的 OB 雷達狀態
            if engine_params_version != real_time_streamer.ob_radar_params_version:
                sim_ob_engine.update_params(vars(real_time_streamer.ob_radar_params))
                engine_params_version = real_time_streamer.ob_radar_params_version
            if not sim_seeded:
                sim_ob_engine.evaluate(
                    df_5k_curr,
                    df_15k_curr,
                    df_60k_curr,
                    current_price=float(new_close),
                    current_ts=df_1k_recent['datetime'].iloc[-1],
                    is_history_init=True,
                    pdh=smc_60k.get("pdh"),
                    pdl=smc_60k.get("pdl"),
                )
                sim_seeded = True
            ob_radar_status = sim_ob_engine.evaluate(
                df_5k_curr,
                df_15k_curr,
                df_60k_curr,
                current_price=float(new_close),
                current_ts=df_1k_recent['datetime'].iloc[-1],
                is_history_init=False,
                pdh=smc_60k.get("pdh"),
                pdl=smc_60k.get("pdl"),
            )
            
            tick_vol_sim = random.randint(1, 15)
            tick_type_sim = 1 if change >= 0 else 2
            
            payload = {
                "type": "live_tick",
                "tick": {
                    "time": now_dt.strftime('%H:%M:%S'),
                    "datetime": now_dt.strftime('%Y-%m-%d %H:%M:%S'),
                    "code": "TXFR1",
                    "price": float(new_close),
                    "volume": tick_vol_sim,
                    "total_volume": int(df_1k_recent['volume'].sum()),
                    "tick_type": tick_type_sim,
                    "bid_total": 0,
                    "ask_total": 0
                },
                "candles": {
                    "1k": {
                        "time": str(df_1k_recent.loc[last_idx, 'datetime'].strftime('%Y-%m-%d %H:%M:%S')),
                        "open": float(latest_1k_bar['open']),
                        "high": float(latest_1k_bar['high']),
                        "low": float(latest_1k_bar['low']),
                        "close": float(latest_1k_bar['close']),
                        "volume": int(latest_1k_bar['volume']),
                        "smc": smc_1k
                    },
                    "5k": {
                        "time": str(latest_5k['ts']),
                        "open": float(latest_5k['open']),
                        "high": float(latest_5k['high']),
                        "low": float(latest_5k['low']),
                        "close": float(latest_5k['close']),
                        "volume": int(latest_5k['volume']),
                        "smc": smc_5k
                    },
                    "15k": {
                        "time": str(latest_15k['ts']),
                        "open": float(latest_15k['open']),
                        "high": float(latest_15k['high']),
                        "low": float(latest_15k['low']),
                        "close": float(latest_15k['close']),
                        "volume": int(latest_15k['volume']),
                        "smc": smc_15k
                    },
                    "60k": {
                        "time": str(latest_60k['ts']),
                        "open": float(latest_60k['open']),
                        "high": float(latest_60k['high']),
                        "low": float(latest_60k['low']),
                        "close": float(latest_60k['close']),
                        "volume": int(latest_60k['volume']),
                        "smc": smc_60k
                    }
                },
                "orb": orb_status,
                "ob_radar": ob_radar_status
            }
            
            await manager.broadcast(payload)
            await asyncio.sleep(1.0)
            
    except asyncio.CancelledError:
        logger.info("Simulated live worker task was cancelled.")
    except Exception as e:
        logger.exception("Simulated live worker encountered an error")

@app.websocket("/api/live/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    global active_replay_task, active_worker_kind
    
    try:
        await websocket.send_json({
            "type": "status",
            "message": "實時看盤 WebSocket 連線成功。"
        })
        
        while True:
            data_str = await websocket.receive_text()
            data = json.loads(data_str)
            action = data.get("action")
            
            if action == "start_replay":
                if active_replay_task and not active_replay_task.done():
                    active_replay_task.cancel()
                real_time_streamer.stop_stream()
                    
                date_val = data.get("date", "2026-05-20")
                speed_val = float(data.get("speed", 1.0))
                
                active_worker_kind = "replay"
                active_replay_task = asyncio.create_task(
                    replay_simulator_worker(date_val, speed_val)
                )
                await websocket.send_json({
                    "type": "status",
                    "message": f"已啟動 {date_val} 行情重播，速度 {speed_val}秒/根。"
                })
                
            elif action == "pause_replay" or action == "stop_replay":
                if active_replay_task and not active_replay_task.done():
                    active_replay_task.cancel()
                active_worker_kind = None
                real_time_streamer.stop_stream()
                await websocket.send_json({
                    "type": "status",
                    "message": "行情播放/實時模式已停止。"
                })
                    
            elif action == "start_sim_live":
                if active_replay_task and not active_replay_task.done():
                    active_replay_task.cancel()
                real_time_streamer.stop_stream()
                
                # --- [新增] 模擬實時看盤預載歷史數據 ---
                try:
                    conn = get_db_connection()
                    # 載入最近 2500 筆 1K 數據 (約為 2 天完整交易日數據)
                    query = "SELECT ts, Open as open, High as high, Low as low, Close as close, Volume as volume FROM futures1k WHERE code='TXFR1' ORDER BY ts DESC LIMIT 2500;"
                    df_hist = pd.read_sql_query(query, conn)
                    conn.close()
                    
                    if not df_hist.empty:
                        df_hist = df_hist.iloc[::-1].copy().reset_index(drop=True)
                        df_hist['datetime'] = pd.to_datetime(df_hist['ts'])
                        df_hist = df_hist.drop(columns=['ts'])
                        
                        history_payload = await get_history_init_payload(df_hist, **real_time_streamer.orb_params)
                        await websocket.send_json(history_payload)
                        logger.info("Sent history_init payload to simulated live terminal successfully.")
                except Exception as e:
                    logger.exception("Error sending history init for start_sim_live")
                    
                active_worker_kind = "sim_live"
                active_replay_task = asyncio.create_task(
                    simulated_live_ticks_worker()
                )
                await websocket.send_json({
                    "type": "status",
                    "message": "模擬實時看盤已啟動，每秒鐘動態更新價格。"
                })
                
            elif action == "update_orb_params":
                new_params = data.get("params", {}) or {}
                for k_p, v_p in new_params.items():
                    if k_p == "filter_config" and isinstance(v_p, dict):
                        cur_fc = real_time_streamer.orb_params.setdefault("filter_config", {})
                        cur_fc.update(v_p)
                    else:
                        real_time_streamer.orb_params[k_p] = v_p

                await websocket.send_json({
                    "type": "orb_params_updated",
                    "params": real_time_streamer.orb_params,
                })
                await websocket.send_json({
                    "type": "status",
                    "message": "⚙️ ORB 策略、停損風控與 6 大濾網參數已即時套用。",
                })
                
                # 若為實盤模式或尚未執行重播時，立即重送 history_init 讓圖表重繪 (避免蓋掉歷史重播畫面)
                is_replaying_now = (
                    active_worker_kind == "replay"
                    and active_replay_task is not None
                    and not active_replay_task.done()
                )
                if not is_replaying_now:
                    try:
                        if real_time_streamer.is_active and not real_time_streamer.df_1k_real.empty:
                            history_payload = await get_history_init_payload(
                                real_time_streamer.df_1k_real,
                                **real_time_streamer.orb_params,
                                ob_radar_engine=real_time_streamer.ob_radar_engine,
                            )
                            if history_payload:
                                await websocket.send_json(history_payload)
                        else:
                            conn = get_db_connection()
                            query = "SELECT ts, Open as open, High as high, Low as low, Close as close, Volume as volume FROM futures1k WHERE code='TXFR1' ORDER BY ts DESC LIMIT 2500;"
                            df_hist = pd.read_sql_query(query, conn)
                            conn.close()
                            if not df_hist.empty:
                                df_hist = df_hist.iloc[::-1].copy().reset_index(drop=True)
                                df_hist['datetime'] = pd.to_datetime(df_hist['ts'])
                                df_hist = df_hist.drop(columns=['ts'])
                                df_hist['session'] = df_hist['datetime'].apply(get_session)
                                history_payload = await get_history_init_payload(df_hist, **real_time_streamer.orb_params)
                                await websocket.send_json(history_payload)
                                logger.info("Successfully updated ORB params and sent updated history_init payload.")
                    except Exception as e:
                        logger.exception("Error updating ORB params and sending history init")
                
            elif action == "update_ob_radar_params":
                new_params = data.get("params", {}) or {}
                for k_param, v_param in new_params.items():
                    if hasattr(real_time_streamer.ob_radar_params, k_param):
                        setattr(real_time_streamer.ob_radar_params, k_param, v_param)
                real_time_streamer.ob_radar_engine.update_params(new_params)
                real_time_streamer.ob_radar_params = OBRadarLiveParams(
                    **vars(real_time_streamer.ob_radar_engine.params)
                )
                real_time_streamer.ob_radar_params_version += 1
                await websocket.send_json({
                    "type": "ob_radar_params_updated",
                    "params": vars(real_time_streamer.ob_radar_params),
                })
                await websocket.send_json({
                    "type": "status",
                    "message": "⚙️ OB 雷達策略與風控參數已即時套用。",
                })
                if real_time_streamer.is_active and not real_time_streamer.df_1k_real.empty:
                    try:
                        history_payload = await get_history_init_payload(
                            real_time_streamer.df_1k_real,
                            **real_time_streamer.orb_params,
                            ob_radar_engine=real_time_streamer.ob_radar_engine,
                        )
                        if history_payload:
                            await websocket.send_json(history_payload)
                    except Exception:
                        logger.exception("Error refreshing history_init after OB radar params update")

            elif action == "start_real_live":
                if active_replay_task and not active_replay_task.done():
                    active_replay_task.cancel()
                
                # 檢查 Shioaji Client 是否登入
                if not hasattr(app.state, 'api') or app.state.api is None:
                     await websocket.send_json({
                          "type": "error",
                          "message": "❌ Shioaji API 未登入！請在環境變數或 .env 中設置 SHIOAJI_API_KEY 與 SHIOAJI_SECRET_KEY 並重啟服務以啟用實盤行情。"
                     })
                     continue
                
                success = real_time_streamer.start_stream(app.state.api)
                if success:
                     # --- 啟動實盤時自動校準對齊最新 K 棒並推送歷史 ---
                     try:
                          if not real_time_streamer.df_1k_real.empty:
                               last_db_dt = real_time_streamer.df_1k_real['datetime'].iloc[-1]
                               now_dt = datetime.now()
                               if (now_dt - last_db_dt).total_seconds() > 60:
                                   await real_time_streamer._recover_kbars_gap(last_db_dt, now_dt)
                               history_payload = await get_history_init_payload(
                                   real_time_streamer.df_1k_real,
                                   **real_time_streamer.orb_params,
                                   ob_radar_engine=real_time_streamer.ob_radar_engine,
                               )
                               await websocket.send_json(history_payload)
                               logger.info("Sent history_init payload to real live terminal successfully.")
                     except Exception as e:
                          logger.exception("Error sending history init for start_real_live")
                          
                     await websocket.send_json({
                          "type": "status",
                          "message": "🟢 成功串接 Shioaji 台指期 (TXFR1) 實時串流行情！等待 Tick 推送中..."
                     })
                else:
                     await websocket.send_json({
                          "type": "error",
                          "message": "❌ 啟動 Shioaji 即時行情訂閱失敗，請檢查 API 連線或合約狀態。"
                     })
                     
    except WebSocketDisconnect:
        manager.disconnect(websocket)
        logger.info("WebSocket connection disconnected.")
        # 如果沒有活躍的連接，主動關閉 Shioaji 訂閱以釋放流量
        if len(manager.active_connections) == 0:
             real_time_streamer.stop_stream()
             if active_replay_task and not active_replay_task.done():
                  active_replay_task.cancel()
    except Exception as e:
        logger.exception("WebSocket error")
        manager.disconnect(websocket)
        if len(manager.active_connections) == 0:
             real_time_streamer.stop_stream()
             if active_replay_task and not active_replay_task.done():
                  active_replay_task.cancel()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)


