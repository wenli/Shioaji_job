"""測試設定管理服務、主控台設定 API、排程器重啟及安裝腳本完整性。

所有涉及 .env 與 SQLite 的測試一律使用 tmp_path，絕不修改專案真實的 .env 與資料庫。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import download_futures_data as dfd
import scheduler_manager as sm
from app import main as app_main
from app import settings_service

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _clear_shioaji_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "SHIOAJI_API_KEY",
        "SHIOAJI_SECRET_KEY",
        "SHIOAJI_ENV",
        "SHIOAJI_SIMULATION",
        "DB_NAME",
        "DEFAULT_START_DATE",
        "TARGET_CODE",
    ):
        monkeypatch.delenv(key, raising=False)


class TestSettingsService:
    def test_placeholder_and_mask_secret(self):
        assert settings_service.is_placeholder(None) is True
        assert settings_service.is_placeholder("") is True
        assert settings_service.is_placeholder("your_shioaji_api_key_here") is True
        assert settings_service.is_placeholder("your_shioaji_secret_key_here") is True
        assert settings_service.is_placeholder("real_key_1234") is False

        assert settings_service.mask_secret("") == ""
        assert settings_service.mask_secret("your_shioaji_secret_key_here") == ""
        assert settings_service.mask_secret("abcd") == "••••"
        assert settings_service.mask_secret("super_secret_9876") == "••••9876"

    def test_is_simulation_env_priority(self, monkeypatch: pytest.MonkeyPatch):
        _clear_shioaji_env(monkeypatch)
        assert dfd.is_simulation_env() is True

        monkeypatch.setenv("SHIOAJI_SIMULATION", "False")
        assert dfd.is_simulation_env() is False

        # SHIOAJI_ENV 優先於舊版 SHIOAJI_SIMULATION
        monkeypatch.setenv("SHIOAJI_ENV", "simulation")
        assert dfd.is_simulation_env() is True

        monkeypatch.setenv("SHIOAJI_ENV", "production")
        monkeypatch.setenv("SHIOAJI_SIMULATION", "True")
        assert dfd.is_simulation_env() is False

    def test_save_and_get_preserves_comments_and_secret(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _clear_shioaji_env(monkeypatch)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "# User custom comment\nCUSTOM_VAR=keep_me\n", encoding="utf-8"
        )
        old_db_name = dfd.DB_NAME
        try:
            settings_service.save_env_settings(
                {
                    "api_key": "MY_API_KEY",
                    "secret_key": "MY_SECRET_1234",
                    "shioaji_env": "production",
                    "db_name": str(tmp_path / "custom.db"),
                    "default_start_date": "2025-01-01",
                },
                env_path=env_file,
                sync_environ=True,
            )

            content = env_file.read_text(encoding="utf-8")
            assert "# User custom comment" in content
            assert "CUSTOM_VAR=keep_me" in content
            assert "SHIOAJI_ENV=production" in content
            assert "SHIOAJI_SIMULATION=False" in content

            pub = settings_service.get_public_settings(
                env_path=env_file, base_dir=tmp_path
            )
            assert pub["api_key"] == "MY_API_KEY"
            assert pub["has_api_key"] is True
            assert pub["has_secret_key"] is True
            assert pub["secret_key_masked"] == "••••1234"
            assert "secret_key" not in pub
            assert pub["shioaji_env"] == "production"
            assert pub["needs_setup"] is False
            assert pub["default_start_date"] == "2025-01-01"

            # 更新 DB 與環境但留空 secret_key 時，不可覆蓋既有金鑰
            settings_service.save_env_settings(
                {
                    "api_key": "MY_API_KEY",
                    "secret_key": "",
                    "shioaji_env": "simulation",
                    "db_name": str(tmp_path / "another.db"),
                },
                env_path=env_file,
                sync_environ=True,
            )
            env_map = settings_service.read_env_map(env_file)
            assert env_map["SHIOAJI_SECRET_KEY"] == "MY_SECRET_1234"
            assert env_map["SHIOAJI_ENV"] == "simulation"
            assert env_map["SHIOAJI_SIMULATION"] == "True"
            assert dfd.get_db_name() == str(tmp_path / "another.db")
        finally:
            dfd.DB_NAME = old_db_name

    def test_inspect_db_states(self, tmp_path: Path):
        # 不存在的路徑：valid_sqlite=True, exists=False
        missing = settings_service.inspect_db("new_empty.db", base_dir=tmp_path)
        assert missing["exists"] is False
        assert missing["valid_sqlite"] is True
        assert missing["row_count_1k"] == 0

        # 無效檔案：非 SQLite 格式
        bad_file = tmp_path / "not_sqlite.db"
        bad_file.write_text("hello world", encoding="utf-8")
        bad_info = settings_service.inspect_db(str(bad_file), base_dir=tmp_path)
        assert bad_info["exists"] is True
        assert bad_info["valid_sqlite"] is False
        assert bad_info["error"]

        # 有效資料庫含 futures1k 資料
        valid_db = tmp_path / "valid.db"
        conn = sqlite3.connect(str(valid_db))
        conn.execute(
            "CREATE TABLE futures1k (code TEXT, ts TIMESTAMP, open REAL, high REAL, low REAL, close REAL, volume INTEGER, PRIMARY KEY (code, ts))"
        )
        conn.execute(
            "INSERT INTO futures1k VALUES ('TXFR1', '2026-01-02 09:00:00', 23000, 23010, 22990, 23005, 100)"
        )
        conn.execute(
            "INSERT INTO futures1k VALUES ('TXFR1', '2026-01-02 09:01:00', 23005, 23020, 23000, 23015, 150)"
        )
        conn.commit()
        conn.close()

        ok_info = settings_service.inspect_db(str(valid_db), base_dir=tmp_path)
        assert ok_info["exists"] is True
        assert ok_info["valid_sqlite"] is True
        assert ok_info["row_count_1k"] == 2
        assert ok_info["latest_1k"] == "2026-01-02 09:01:00"


class TestSettingsAPI:
    def test_settings_endpoints_and_hot_reconnect(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _clear_shioaji_env(monkeypatch)
        env_file = tmp_path / ".env"
        db_file = tmp_path / "wizard_test.db"
        old_db_name = dfd.DB_NAME

        monkeypatch.setattr(settings_service, "ENV_FILE_PATH", env_file)
        monkeypatch.setattr(settings_service, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(dfd, "connect_shioaji", lambda: (None, "尚未設定 Shioaji API 金鑰"))
        monkeypatch.setattr(sm, "stop_scheduler", lambda: None)
        monkeypatch.setattr(sm, "restart_scheduler", lambda api: None)

        # 不觸發 lifespan 的真實登入
        app_main.app.state.api = None
        client = TestClient(app_main.app)
        try:
            # 1. 初始未設定狀態
            res_get = client.get("/api/settings")
            assert res_get.status_code == 200
            data = res_get.json()
            assert data["needs_setup"] is True
            assert data["connected"] is False
            assert "secret_key" not in data

            # 2. 無效環境參數被拒
            res_bad_env = client.post(
                "/api/settings",
                json={"shioaji_env": "invalid", "db_name": str(db_file)},
            )
            assert res_bad_env.status_code == 400

            # 3. 無效 DB 檔案被拒
            bad_db = tmp_path / "bad.db"
            bad_db.write_bytes(b"NOT A SQLITE FILE")
            res_bad_db = client.post(
                "/api/settings",
                json={"shioaji_env": "simulation", "db_name": str(bad_db)},
            )
            assert res_bad_db.status_code == 400

            # 4. 離線模式儲存並自動初始化新 DB
            res_offline = client.post(
                "/api/settings",
                json={
                    "api_key": "",
                    "secret_key": "",
                    "shioaji_env": "simulation",
                    "db_name": str(db_file),
                    "default_start_date": "2024-06-01",
                    "reconnect": True,
                },
            )
            assert res_offline.status_code == 200
            off = res_offline.json()
            assert off["saved"] is True
            assert off["connected"] is False
            assert off["needs_setup"] is True
            assert db_file.exists()

            # 5. Mock Shioaji 登入成功 -> /api/status 顯示 Online
            fake_api = MagicMock()
            monkeypatch.setattr(dfd, "connect_shioaji", lambda: (fake_api, None))
            res_ok = client.post(
                "/api/settings",
                json={
                    "api_key": "REAL_KEY",
                    "secret_key": "REAL_SECRET_4321",
                    "shioaji_env": "simulation",
                    "db_name": str(db_file),
                    "default_start_date": "2024-06-01",
                    "reconnect": True,
                },
            )
            assert res_ok.status_code == 200
            ok_data = res_ok.json()
            assert ok_data["connected"] is True
            assert ok_data["login_error"] is None
            assert ok_data["secret_key_masked"] == "••••4321"
            assert "secret_key" not in ok_data

            res_status = client.get("/api/status")
            assert res_status.status_code == 200
            st = res_status.json()
            assert st["status"] == "Online"
            assert st["needs_setup"] is False
            assert st["has_data"] is False

            # 6. Mock Shioaji 登入失敗 -> 回報錯誤且轉為 Offline
            monkeypatch.setattr(
                dfd, "connect_shioaji", lambda: (None, "Invalid API Key")
            )
            res_fail = client.post(
                "/api/settings",
                json={
                    "api_key": "WRONG_KEY",
                    "secret_key": "",
                    "shioaji_env": "simulation",
                    "db_name": str(db_file),
                    "default_start_date": "2024-06-01",
                    "reconnect": True,
                },
            )
            assert res_fail.status_code == 200
            fail_data = res_fail.json()
            assert fail_data["saved"] is True
            assert fail_data["connected"] is False
            assert fail_data["login_error"] == "Invalid API Key"
            # Secret key 未被空白覆寫
            assert fail_data["has_secret_key"] is True

            res_sync = client.post("/api/sync")
            assert res_sync.status_code == 503
        finally:
            app_main.app.state.api = None
            dfd.DB_NAME = old_db_name


class TestSchedulerAndAssets:
    def test_scheduler_stop_and_restart_no_exception(self):
        sm.stop_scheduler()
        first = sm.scheduler
        fake_api = MagicMock()
        fake_api.Contracts.Futures.TXF.TXFR1.code = "TXFR1"
        try:
            sm.restart_scheduler(fake_api)
            assert sm.scheduler.running is True
            sm.stop_scheduler()
            assert sm.scheduler is not first
            assert sm.scheduler.running is False
        finally:
            sm.stop_scheduler()

    def test_dashboard_contains_settings_wizard(self):
        html = (PROJECT_ROOT / "frontend" / "dashboard.html").read_text(encoding="utf-8")
        for token in (
            "btn-open-settings",
            "settings-modal",
            "onboarding-banner",
            "/api/settings",
            "/api/settings/inspect-db",
            "setup_wizard_dismissed",
        ):
            assert token in html, f"dashboard.html missing {token}"

    def test_batch_scripts_integrity(self):
        install_bat = PROJECT_ROOT / "install.bat"
        start_bat = PROJECT_ROOT / "start.bat"
        assert install_bat.exists()
        assert start_bat.exists()

        for bat in (install_bat, start_bat):
            raw = bat.read_bytes()
            assert not raw.startswith(b"\xef\xbb\xbf"), f"{bat.name} must not have UTF-8 BOM"
            assert b"\r\n" in raw, f"{bat.name} must use CRLF line endings"
            # 確保不含裸 LF
            stripped = raw.replace(b"\r\n", b"")
            assert b"\n" not in stripped, f"{bat.name} contains bare LF line endings"

        install_text = install_bat.read_text(encoding="utf-8")
        assert "UV_PYTHON_INSTALL_DIR" in install_text
        assert "--no-launch" in install_text
        assert "--no-shortcut" in install_text
        assert "Existing .env preserved" in install_text
        assert "GetFolderPath('Desktop')" in install_text

        start_text = start_bat.read_text(encoding="utf-8")
        assert 'call "%PROJECT_DIR%\\install.bat" --no-launch' in start_text
