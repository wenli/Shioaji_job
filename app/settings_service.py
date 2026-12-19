"""設定管理、.env 安全讀寫與 SQLite 資料庫檢視服務。"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import dotenv_values, set_key

import download_futures_data as dfd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE_PATH = PROJECT_ROOT / ".env"
PLACEHOLDER_KEYS = {"", "your_shioaji_api_key_here", "your_shioaji_secret_key_here"}
SQLITE_HEADER = b"SQLite format 3\x00"


def is_placeholder(val: Optional[str]) -> bool:
    """判斷金鑰值是否為空或範本佔位符。"""
    if val is None:
        return True
    return val.strip() in PLACEHOLDER_KEYS


def mask_secret(secret: Optional[str]) -> str:
    """將敏感金鑰遮罩顯示，絕不回傳完整明文。"""
    if is_placeholder(secret):
        return ""
    cleaned = secret.strip()  # type: ignore[union-attr]
    if len(cleaned) >= 6:
        return "••••" + cleaned[-4:]
    return "••••"


def resolve_db_path(db_name: str, base_dir: Optional[Path] = None) -> Path:
    """將相對資料庫路徑相對於 base_dir 解析，絕對路徑原樣回傳。"""
    resolved_base = PROJECT_ROOT if base_dir is None else base_dir
    raw = (db_name or "").strip() or "Shioaji.db"
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    return (resolved_base / path).resolve()


def _normalize_env_mode(env_val: Optional[str], sim_val: Optional[str]) -> str:
    """統一解析運行環境為 'simulation' 或 'production'。"""
    if env_val is not None and env_val.strip() != "":
        return "production" if env_val.strip().lower() == "production" else "simulation"
    if sim_val is not None and sim_val.strip() != "":
        return "production" if sim_val.strip().lower() in ("false", "0", "no") else "simulation"
    return "simulation"


def inspect_db(
    db_name: str,
    code: str = "TXFR1",
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """檢查指定 SQLite 資料庫路徑是否可用、是否存在及 1K 資料筆數。"""
    resolved_base = PROJECT_ROOT if base_dir is None else base_dir
    raw = (db_name or "").strip() or "Shioaji.db"
    resolved = resolve_db_path(raw, base_dir=resolved_base)
    info: Dict[str, Any] = {
        "raw_value": raw,
        "path": str(resolved),
        "exists": False,
        "valid_sqlite": True,
        "size_mb": 0.0,
        "row_count_1k": 0,
        "latest_1k": None,
        "error": None,
    }

    if not resolved.exists():
        return info

    if resolved.is_dir():
        info["exists"] = True
        info["valid_sqlite"] = False
        info["error"] = "指定的路徑是資料夾，請輸入 .db 檔案路徑。"
        return info

    info["exists"] = True
    try:
        size_bytes = resolved.stat().st_size
        info["size_mb"] = round(size_bytes / (1024 * 1024), 2)

        # 空檔案視為尚未初始化的新資料庫，非空則驗證 SQLite 檔頭
        if size_bytes > 0:
            with open(resolved, "rb") as f:
                header = f.read(16)
            if header != SQLITE_HEADER:
                info["valid_sqlite"] = False
                info["error"] = "此檔案不是有效的 SQLite 資料庫格式。"
                return info

        conn = sqlite3.connect(str(resolved), timeout=10.0)
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA schema_version")
            cursor.fetchone()

            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='futures1k'"
            )
            if cursor.fetchone() is not None:
                cursor.execute(
                    "SELECT COUNT(*), MAX(ts) FROM futures1k WHERE code = ?",
                    (code,),
                )
                row_count, max_ts = cursor.fetchone()
                if not row_count:
                    cursor.execute("SELECT COUNT(*), MAX(ts) FROM futures1k")
                    row_count, max_ts = cursor.fetchone()
                info["row_count_1k"] = int(row_count or 0)
                info["latest_1k"] = str(max_ts) if max_ts is not None else None
        finally:
            conn.close()
    except Exception as exc:
        info["valid_sqlite"] = False
        info["error"] = f"無法讀取 SQLite 資料庫：{exc}"

    return info


def read_env_map(env_path: Optional[Path] = None) -> Dict[str, str]:
    """讀取 .env 檔為字典（檔案不存在時回傳空字典）。"""
    target_env = ENV_FILE_PATH if env_path is None else env_path
    if not target_env.exists():
        return {}
    raw = dotenv_values(str(target_env))
    return {k: (v if v is not None else "") for k, v in raw.items()}


def get_public_settings(
    env_path: Optional[Path] = None,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """取得可安全回傳給前端的設定狀態（不含明文 Secret Key）。"""
    target_env = ENV_FILE_PATH if env_path is None else env_path
    resolved_base = PROJECT_ROOT if base_dir is None else base_dir
    env_map = read_env_map(env_path=target_env)

    def _get(key: str, default: str = "") -> str:
        if key in env_map and env_map[key] != "":
            return env_map[key]
        return os.getenv(key, default)

    raw_api_key = _get("SHIOAJI_API_KEY", "").strip()
    raw_secret_key = _get("SHIOAJI_SECRET_KEY", "").strip()
    has_api_key = not is_placeholder(raw_api_key)
    has_secret_key = not is_placeholder(raw_secret_key)

    shioaji_env = _normalize_env_mode(
        env_map.get("SHIOAJI_ENV") or os.getenv("SHIOAJI_ENV"),
        env_map.get("SHIOAJI_SIMULATION") or os.getenv("SHIOAJI_SIMULATION"),
    )
    db_name = _get("DB_NAME", "Shioaji.db").strip() or "Shioaji.db"
    default_start_date = _get("DEFAULT_START_DATE", "2024-01-01").strip() or "2024-01-01"
    target_code = _get("TARGET_CODE", "TXFR1").strip() or "TXFR1"

    return {
        "api_key": raw_api_key if has_api_key else "",
        "has_api_key": has_api_key,
        "has_secret_key": has_secret_key,
        "secret_key_masked": mask_secret(raw_secret_key),
        "shioaji_env": shioaji_env,
        "db_name": db_name,
        "default_start_date": default_start_date,
        "target_code": target_code,
        "needs_setup": not (has_api_key and has_secret_key),
        "db_info": inspect_db(db_name, code=target_code, base_dir=resolved_base),
    }


def validate_date_str(value: str) -> bool:
    """驗證日期字串是否符合 YYYY-MM-DD 格式。"""
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def save_env_settings(
    updates: Dict[str, Any],
    env_path: Optional[Path] = None,
    sync_environ: bool = True,
) -> Dict[str, str]:
    """安全更新 .env 檔案並保留既有註解與未指定欄位。"""
    target_env = ENV_FILE_PATH if env_path is None else env_path
    target_env.parent.mkdir(parents=True, exist_ok=True)
    if not target_env.exists():
        target_env.write_text("", encoding="utf-8")

    to_write: Dict[str, str] = {}

    if "api_key" in updates and updates["api_key"] is not None:
        to_write["SHIOAJI_API_KEY"] = str(updates["api_key"]).strip()

    # secret_key 為 None 或空字串時不覆蓋既有值，方便僅修改 DB 或環境
    if "secret_key" in updates and updates["secret_key"] is not None:
        cleaned_secret = str(updates["secret_key"]).strip()
        if cleaned_secret != "":
            to_write["SHIOAJI_SECRET_KEY"] = cleaned_secret

    if "shioaji_env" in updates and updates["shioaji_env"] is not None:
        env_mode = str(updates["shioaji_env"]).strip().lower()
        to_write["SHIOAJI_ENV"] = env_mode
        to_write["SHIOAJI_SIMULATION"] = "False" if env_mode == "production" else "True"

    if "db_name" in updates and updates["db_name"] is not None:
        to_write["DB_NAME"] = str(updates["db_name"]).strip() or "Shioaji.db"

    if "default_start_date" in updates and updates["default_start_date"] is not None:
        to_write["DEFAULT_START_DATE"] = str(updates["default_start_date"]).strip()

    if "target_code" in updates and updates["target_code"] is not None:
        cleaned_code = str(updates["target_code"]).strip()
        if cleaned_code:
            to_write["TARGET_CODE"] = cleaned_code

    for key, value in to_write.items():
        set_key(str(target_env), key, value, quote_mode="never")
        if sync_environ:
            os.environ[key] = value

    if sync_environ and "DB_NAME" in to_write:
        dfd.reload_db_name()

    return to_write
