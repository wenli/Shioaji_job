# 台指期自動化量化回測與即時交易系統 (Futures SMC / ORB Pro)

基於 Shioaji 永豐金證券 API 與本機 SQLite 資料庫打造的一站式台指期（`TXFR1` / `MTX` / `TX`）量化研究與即時看盤平台，整合 **歷史資料查詢與結構分析 (`/history`)**、**OB 觸及即時雷達回測與終端 (`/smc_backtest`, `/live`)**、**ORB 開盤區間突破回測優化與終端 (`/orb_backtest`, `/orb_terminal`)**，以及 **單筆交易深度覆盤 (`/trade_detail`, `/orb_trade_detail`)**。支援嚴格零未來函數回測、實盤手續費／期交稅／滑價摩擦、參數雙向同步與零風險模擬交易（Paper Trading）。

> [!WARNING]
> **免責聲明 (Disclaimer)**：本軟體僅供教育和研究用途。期貨/股票交易具有高度風險，可能導致重大損失。歷史績效（含回測）不代表未來表現。使用風險自負，作者不承擔任何財務損失責任。  
> *This software is for educational and research purposes only. Futures and stock trading involve substantial risk of loss. Past performance (including backtesting results) does not guarantee future performance. Use at your own risk; the author assumes no responsibility for any financial loss.*

> [!IMPORTANT]
> 📖 **[系統使用與操作手冊 (docs/user_guide.md)](docs/user_guide.md)** 已同步更新！內容包含 **8 張最新實機操作畫面**、3 分鐘快速啟動、Mermaid 系統與混合觸發流程圖、OB 雷達三模型／ORB 6 大濾網參數對照表、風險口數公式與常見問題排錯。

## 🖼️ 系統畫面預覽

| 系統主控制面板 (`/`) | OB 觸及即時雷達終端 (`/live`) |
| :---: | :---: |
| ![系統主控制面板](docs/images/dashboard_snapshot.png) | ![OB 觸及即時雷達終端](docs/images/smc_terminal_snapshot.png) |

> 完整 8 頁操作畫面（含 `/history`、`/smc_backtest`、`/orb_backtest`、`/orb_terminal` 與兩頁單筆深度覆盤）請見 **[docs/user_guide.md](docs/user_guide.md)**。

---

## 🌟 核心功能亮點

### 1. 🗂️ 多週期數據下載與台北時區對齊
* 下載 Shioaji 原生 **1K** 台指期分線（結束時間標記：日盤 `08:46–13:45`、夜盤 `15:01–05:00`），自動過濾價格異常、休市空棒與週末演練測試棒，並以 `closed='right'` 嚴格聚合為 **5K、15K、30K、60K、1D**（消除收盤幽靈棒），儲存於 SQLite（`download_futures_data.py`）。
* **期交所分盤與交易日對齊**：`30K` 日盤採 `offset='15min'`（`09:15–13:45`）、`60K` 日盤採 `offset='45min'`（`09:45–13:45`），`1D` 按台指期全盤交易日（前日夜盤 `15:01–05:00` ＋ 當日日盤 `08:46–13:45`）聚合，自動跨週末與國定連假、不產生週六虛擬日 K。
* **盤中 `upsert` 覆寫與 16 天回撈窗格**：每分鐘同步採 `ON CONFLICT DO UPDATE` 覆寫未收盤殘棒，並回撈 16 天 `1K` 重算高週期（涵蓋連假夜盤），確保盤中與歷史數據完整一致。
* **台北時區 (`Asia/Taipei`, UTC+8) 強制防護**：前後端統一固定台北時間解析與格式化，避免跨時區瀏覽器造成 K 線座標偏移。

### 2. 📡 OB 觸及即時雷達：回測 (`/smc_backtest`) 與即時終端 (`/live`)
* **三大實戰模型**：
  1. ⭐ **高勝率共振 (`resonance`)**：`60K EMA20` 順勢 ＋ `60K` 24 根 DR 折溢價/OB ＋ `5K` Galen Woods PA（`TBF` / `Pinbar` / `Engulfing`），支援 `S+` / `S+_A` 評級與 ATR 停損倍數。
  2. 🛡️ **左側 OB POI 掛單 (`left_poi`)**：監控 `1D > 60K > 15K > 5K` 未緩解 OB，價格回踩 **50% 中軸** 立即限價進場。
  3. ⚡ **右側 OB 突破確認 (`right_confirm`)**：近 `N` 根 `5K` 觸及未緩解 OB 後，等待收盤確立突破邊緣進場。
* **嚴格零未來函數與風控**：前一日 `1D` 趨勢濾網（`Close vs 20MA vs 60MA`）僅取前日已收盤日線；支援 `split_tp`（TP1 平 50% ＋ 移保本 BE → 剩餘拚 TP2）、`day_trade` 當盤強平／`swing` 波段留倉，以及三模式一鍵對比排行與 `/trade_detail` 覆盤。
* **即時終端 (`/live`)**：
  * **2x2 四宮格 (`1K` / `5K` / `15K` / `60K`)** ＋ 頂部 **1D & 60K 雷達 HUD** ＋ 自動預載 **21 天日內 + 120 天 1D** 歷史暖機。
  * **混合精準觸發**：左側 POI 觸價即時觸發；共振與右側突破於 `5K` 成型中亮盤中預警、`5K` 收盤確認才發正式進場訊號。
  * 內建 **活躍 OB 雷達清單**、支援分批保本與「🤖 自動跟單主模式」的模擬交易管理中心，並透過 `localStorage`（`ob_radar_futures_prefs_v1`）與 `/smc_backtest` 同步資金風控偏好。

### 3. 🎯 ORB 開盤區間突破：回測優化 (`/orb_backtest`) 與即時終端 (`/orb_terminal`)
* **3 套一鍵推薦方案**：內建「👑 日盤 15m 黃金推薦」、「🛡️ 穩健 30m 防守」、「🌙 日夜盤全時段平衡」。
* **6 大突破過濾管道 (`app/strategy/orb_filters.py`)**：
  1. `VolumeSpikeFilter`（動態 `vol_ma_period` 成交量突波）
  2. `MomentumFilter`（日/夜盤雙動能門檻）
  3. `VWAPFilter`（按日/夜盤別獨立重置的 VWAP 順勢過濾）
  4. `OverExtensionFilter`（ATR 與 ORB 寬度雙重過度延伸保護）
  5. `PriceActionFilter`（突破 K 棒實體佔比與反向影線比例）
  6. `OpeningRangeStructureFilter`（開盤區間寬度與 ATR 倍數上下限）
* **4 種停損模式與網格最佳化**：支援 `atr_dynamic`、`bar_extreme`、`range_edge`、`fixed_points` 與 `retry_after_filter_reject` 同盤重試；提供雙軌淨值/水下回撤圖、濾網攔截漏斗圖、多維度拆解、上限 240 組的自訂網格最佳化器（一鍵套用冠軍參數）與 `/orb_trade_detail` 覆盤。
* **即時終端 (`/orb_terminal`)**：
  * **60/40 主副圖配置**：左側 `1K` 主圖疊加動態 ORB 軌道、**盤別重置 VWAP 曲線**與放行/攔截標記；右側 `5K` / `15K` 趨勢圖（皆含成交量柱狀圖）。
  * 頂部 **ORB & 6 大濾網即時診斷列**、**1K 盤中預警 + 1K 收盤確認**、對齊回測手續費／期交稅／滑價的模擬交易（含「🤖 自動跟單」）、**即時逐筆成交 (Time & Sales)**，並透過 `localStorage`（`orb_strategy_prefs_v1`）與 `/orb_backtest` 雙向同步設定。

### 4. 🔍 期貨歷史資料查詢與結構分析 (`/history`)
* 掃描本機 SQLite 可用合約與日期區間（單次回傳上限 `10,000` 根防卡頓），支援 `1K / 5K / 15K / 30K / 60K / 1D`、日/夜盤篩選、`MA5/20/60`、分盤 `VWAP`、`FVG`、`OB` 與 `ORB 15m/30m` 疊加，點擊 OHLCV 明細列即可定位圖表 K 棒。

---

## 🚀 快速安裝與啟動

### 方式一：Windows 一鍵安裝（推薦，免預先安裝 Python）
1. 下載並解壓本專案至任意資料夾（例如 `D:\Shioaji_job`）。
2. 直接雙擊根目錄的 **`install.bat`**：
   * 自動下載獨立版 `uv` 至專案內 `.tools\uv\`（不需管理員權限、不汙染系統環境）。
   * 自動建立隔離的 **Python 3.12** 與 `.venv` 虛擬環境並安裝精簡相依套件。
   * 驗證核心模組、自動產生 `.env`（若已存在則保留不覆寫）、建立桌面捷徑 **Futures SMC Pro** 並啟動伺服器與瀏覽器。
3. 首次開啟瀏覽器主控台 `/` 時會自動彈出「**⚙️ 系統設定精靈**」：
   * 直接在網頁填寫 **Shioaji API Key / Secret Key**、選擇運行環境（`simulation` / `production`），或貼上電腦中**既有的歷史 `.db` 資料庫路徑**。
   * 儲存後會立即寫入 `.env` 並熱重連 Shioaji（無需手動編輯記事本或重啟程式）。
4. **日常啟動**：雙擊桌面捷徑或 `start.bat`（若不小心直接先點 `start.bat`，也會自動偵測並呼叫 `install.bat` 完成安裝）。
5. **修復或覆蓋更新**：未來更新程式後直接覆蓋檔案（請保留既有 `.env` 與 `.db`），再重跑一次 `install.bat` 即可安全同步套件且不會覆寫您的金鑰與歷史資料。

### 方式二：開發者手動安裝
```bash
pip install -r requirements.txt
python app/main.py
```

### `.env` 環境變數參考（也可直接由網頁「⚙️ 系統設定」維護）
參考專案根目錄的 `.env.example`：

```ini
# Shioaji 永豐金證券 API 憑證（可留空，啟動後於網頁主控台「系統設定」填寫）
SHIOAJI_API_KEY=your_shioaji_api_key_here
SHIOAJI_SECRET_KEY=your_shioaji_secret_key_here

# SQLite 資料庫路徑（預設專案內 Shioaji.db，亦可填入既有 .db 絕對路徑）
DB_NAME=Shioaji.db

# 運行環境（simulation 模擬環境 / production 正式環境）
SHIOAJI_ENV=simulation

# 首次歷史 K 線同步起始日（YYYY-MM-DD）
DEFAULT_START_DATE=2024-01-01

# 目標期貨連續合約代碼
TARGET_CODE=TXFR1
```

### 資料維護與修復指令（選用）
若舊資料庫曾存有錯位高週期、休市空棒或盤中殘缺 `1K` 棒，可執行以下指令（皆會自動先備份 SQLite 資料庫）：

```bash
# 清除異常/休市 1K 棒，並由既有 futures1k 重新計算 5K～1D
python download_futures_data.py --rebuild

# 分段向 Shioaji 重抓指定區間權威 1K（每 30 天一段，upsert 覆寫）並自動重建 5K～1D
python download_futures_data.py --refetch 2025-01-01 2026-12-22
```

### 啟動後頁面入口

| 網址 | 頁面說明 |
| :--- | :--- |
| `http://127.0.0.1:8000/` | 主控制面盤（資料同步、API 狀態、設定精靈與各模組導覽） |
| `http://127.0.0.1:8000/history` | 期貨歷史資料查詢與結構分析 |
| `http://127.0.0.1:8000/smc_backtest` | OB 觸及即時雷達 · 3 模型回測系統 |
| `http://127.0.0.1:8000/live` | OB 觸及即時雷達 · 三模型實時交易終端 |
| `http://127.0.0.1:8000/orb_backtest` | ORB 策略量化回測與參數最佳化平台 |
| `http://127.0.0.1:8000/orb_terminal` | ORB 開盤區間突破 · 即時交易終端 |

詳細操作流程與參數說明請見 👉 **[docs/user_guide.md](docs/user_guide.md)**

---

## 📁 專案目錄架構

* `install.bat` - Windows 一鍵安裝／修復腳本（自動下載本地版 `uv`、建立隔離 Python 3.12 `.venv`、安裝套件、建立桌面捷徑，保留既有 `.env` 與資料庫）。
* `start.bat` - Windows 日常啟動腳本（自動偵測 `.venv`，未安裝時自動觸發 `install.bat`，清理 Port 8000 並啟動伺服器）。
* `app/main.py` - FastAPI 主服務、系統設定精靈 API 與 `/api/live/ws` 即時／重播 WebSocket 廣播中心。
* `app/settings_service.py` - `.env` 安全讀寫（Secret Key 遮罩）、SQLite 資料庫檢查與設定狀態服務。
* `app/history_service.py` - 歷史 K 線查詢、盤別過濾與指標計算服務。
* `app/strategy/ob_radar_backtest.py` - OB 觸及即時雷達 3 模型回測引擎（`OBRadarConfig`, `OBRadarBacktester`）。
* `app/strategy/order_block.py` - 多時區 Order Block 偵測核心（`OrderBlockTracker`）。
* `app/strategy/orb_filters.py` - ORB 6 大突破過濾管道（`FilterConfig`, `ORBFilterPipeline`）。
* `app/realtime/ob_radar_live.py` - OB 雷達即時狀態機與多週期暖機引擎（`OBRadarLiveEngine`）。
* `app/realtime/live_bars.py` - 即時 1K K 棒建構與伺服器對帳純邏輯。
* `tx_backtest.py` - ORB 回測核心（`ORBBacktestSimulator`）、網格最佳化器、盤別 VWAP 與即時 ORB 狀態計算。
* `download_futures_data.py` - Shioaji 歷史 K 線下載、TAIFEX 分盤／交易日重採樣（`closed='right'`）、`upsert` 入庫與 `--rebuild` / `--refetch` 維運工具。
* `scheduler_manager.py` - `APScheduler` 定時資料同步排程管理器。
* `frontend/dashboard.html` - 主控制面盤（`/`）。
* `frontend/history_explorer.html` - 期貨歷史資料查詢頁面（`/history`）。
* `frontend/smc_backtest_ui.html` - OB 雷達回測平台（`/smc_backtest`）。
* `frontend/live_terminal.html` - OB 雷達即時交易終端（`/live`）。
* `frontend/orb_backtest_ui.html` - ORB 回測與最佳化平台（`/orb_backtest`）。
* `frontend/orb_terminal.html` - ORB 即時交易終端（`/orb_terminal`）。
* `frontend/trade_detail.html` / `frontend/orb_trade_detail.html` - OB 雷達與 ORB 單筆交易深度覆盤頁。
* `docs/user_guide.md` - 完整使用與操作手冊。

---

## 🔗 核心 API 與 WebSocket 端點

| 方法 | 端點 | 說明 |
| :--- | :--- | :--- |
| `GET` | `/` | 渲染系統主控制面盤 UI |
| `GET` | `/history` | 渲染期貨歷史資料查詢與結構分析 UI |
| `GET` | `/smc_backtest` | 渲染 OB 觸及即時雷達 3 模型回測 UI |
| `GET` | `/live` | 渲染 OB 觸及即時雷達三模型交易終端 UI |
| `GET` | `/orb_backtest` | 渲染 ORB 策略量化回測與參數優化 UI |
| `GET` | `/orb_terminal` | 渲染 ORB 開盤區間突破即時交易終端 UI |
| `GET` | `/trade_detail` | 渲染 OB 雷達單筆交易深度覆盤頁 |
| `GET` | `/orb_trade_detail` | 渲染 ORB 單筆交易深度覆盤頁 |
| `GET` | `/api/status` | 查詢 SQLite 同步狀態、Shioaji 連線狀況與首次設定提示 |
| `GET` | `/api/settings` | 取得系統設定狀態（Secret Key 遮罩）與資料庫資訊 |
| `POST` | `/api/settings/inspect-db` | 檢查指定 SQLite 資料庫路徑有效性與 1K 筆數 |
| `POST` | `/api/settings` | 儲存設定至 `.env`、初始化資料表並熱重連 Shioaji |
| `POST` | `/api/sync` | 觸發背景歷史行情下載同步 |
| `GET` | `/api/logs` | 讀取系統與同步日誌 |
| `GET` | `/api/history/meta` | 查詢可用期貨合約、各週期筆數與日期邊界 |
| `GET` | `/api/history/kbars` | 查詢歷史 K 線、區間統計與選配指標 |
| `POST` | `/api/ob-radar/backtest` | 執行單模式 OB 觸及雷達回測 |
| `POST` | `/api/ob-radar/backtest/compare` | 一鍵對比三大 OB 雷達模型並產生排行榜 |
| `POST` | `/api/backtest/orb` | 執行 ORB 策略回測（含 6 大濾網與 4 種停損） |
| `POST` | `/api/backtest/orb/optimize` | 執行 ORB 自訂網格參數最佳化（上限 240 組） |
| `GET` | `/api/backtest/trade_chart` | 取得單筆交易覆盤所需前後區間 K 線資料 |
| `WS` | `/api/live/ws` | 即時看盤與歷史重播 WebSocket 通道（支援 `update_ob_radar_params` 與 `update_orb_params` 動態套用參數） |

---

## ⚠️ 免責聲明 (Disclaimer)

* **繁體中文**：  
  本軟體僅供教育和研究用途。期貨/股票交易具有高度風險，可能導致重大損失。歷史績效（含回測）不代表未來表現。使用風險自負，作者不承擔任何財務損失責任。任何基於本專案或其衍生策略所進行之實際交易操作，盈虧由使用者自行承擔。
* **English**：  
  This software is provided for educational and research purposes only. Trading futures and equities involves substantial financial risk and can result in significant losses. Past performance, including historical backtests, is not indicative of future results. Use at your own risk; the author assumes no liability or responsibility for any financial losses or damages incurred.
