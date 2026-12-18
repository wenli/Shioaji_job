# 台指期自動化量化交易系統 — 使用與操作手冊

本手冊適用於台指期（`TXFR1` 近月連續合約，支援小台指 `MTX` 與大台指 `TX`）自動化量化回測與即時看盤系統，聚焦目前系統的兩大實戰策略主線：**OB 觸及即時雷達三模型** 與 **ORB 開盤區間突破**，涵蓋資料同步、歷史結構查驗、策略回測／最佳化、即時終端重播與模擬交易操作。

---

## 🌟 系統總覽與核心入口

| 路由 | 頁面名稱 | 核心定位 |
| :--- | :--- | :--- |
| `/` | 系統主控制面板 (`dashboard.html`) | Shioaji 連線狀態檢查、SQLite 歷史 K 線同步、各功能模組入口 |
| `/history` | 歷史資料查詢與結構分析 (`history_explorer.html`) | 跨週期 OHLCV 查詢、日/夜盤切換、MA / VWAP / FVG / OB / ORB 疊加查驗 |
| `/smc_backtest` | OB 觸及即時雷達回測 (`smc_backtest_ui.html`) | 三大實戰模型單測與排行榜對比、分批停利、1D 趨勢濾網與淨值回撤分析 |
| `/live` | OB 觸及即時雷達終端 (`live_terminal.html`) | 2x2 多時區監控、三模型同步掃描、混合觸發預警與分批停利模擬交易 |
| `/orb_backtest` | ORB 策略回測與優化平台 (`orb_backtest_ui.html`) | 3 套一鍵預設、6 大濾網診斷、4 種停損模式與多進程網格最佳化 |
| `/orb_terminal` | ORB 開盤區間突破即時終端 (`orb_terminal.html`) | 60/40 主副圖、盤別重置 VWAP 疊加、1K 收盤確認與即時逐筆成交 |
| `/trade_detail` | SMC / OB 單筆深度覆盤 (`trade_detail.html`) | 由 `/smc_backtest` 點擊任一筆交易開啟，檢視進出場 1K/5K 結構明細 |
| `/orb_trade_detail` | ORB 單筆深度覆盤 (`orb_trade_detail.html`) | 由 `/orb_backtest` 點擊任一筆交易開啟，檢視真實 6 大濾網數值與 K 線圖 |

### 端到端量化交易工作流

```mermaid
flowchart LR
    A["1. 系統啟動與資料同步 (/)"] --> B["2. 歷史結構與指標查驗 (/history)"]
    B --> C1["3A. OB 雷達回測對比 (/smc_backtest)"]
    B --> C2["3B. ORB 回測與最佳化 (/orb_backtest)"]
    C1 -- "localStorage: ob_radar_futures_prefs_v1" --> D1["4A. OB 雷達即時終端 (/live)"]
    C2 -- "localStorage: orb_strategy_prefs_v1" --> D2["4B. ORB 即時終端 (/orb_terminal)"]
    C1 --> E1["單筆深度覆盤 (/trade_detail)"]
    C2 --> E2["單筆深度覆盤 (/orb_trade_detail)"]
```

---

## 🚀 1. 3 分鐘快速啟動與環境設定

### 1.1 設定 `.env` 環境變數
首次部署請複製專案根目錄的 `.env.example` 為 `.env`，依需求填入設定：

```ini
# Shioaji 永豐金證券 API 憑證（僅歷史重播與模擬看盤可先保留預設）
SHIOAJI_API_KEY=your_shioaji_api_key_here
SHIOAJI_SECRET_KEY=your_shioaji_secret_key_here

# SQLite 資料庫路徑（建議明確指定，可填相對路徑 Shioaji.db 或絕對路徑）
DB_NAME=Shioaji.db

# 運行環境（simulation 或 production）
SHIOAJI_ENV=simulation
```

> [!NOTE]
> 未填入有效 `SHIOAJI_API_KEY` / `SHIOAJI_SECRET_KEY` 時，系統仍可使用「歷史行情重播」、「模擬看盤」與全部「歷史回測／最佳化」功能；僅點擊「🟢 啟動 Shioaji 實盤」時需要完成 API 登入。

### 1.2 啟動伺服器
直接雙擊專案根目錄的 `start.bat`：
1. 自動偵測 `.venv`、`venv` 或系統 Python 環境。
2. 自動檢查並清理佔用 Port `8000` 的殘留程序。
3. 啟動 FastAPI / Uvicorn 伺服器（`http://127.0.0.1:8000/`）並自動開啟瀏覽器前往主控台。

### 1.3 同步歷史 K 線資料庫
啟動後於主控台 `/` 點擊資料同步功能，系統會將 `TXFR1` 的 `futures1k`、`futures5k`、`futures15k`、`futures60k`、`futures1d` 寫入 SQLite，供後續回測與即時終端多週期暖機使用。

---

## 🖥️ 2. 主控台 (`/`) 與歷史資料查詢 (`/history`)

### 2.1 主控台 (`/`)
- **系統與 API 狀態列**：顯示 Shioaji 連線狀態與資料庫最新同步時間，並提供同步日誌檢視。
- **快捷入口列**：右上角提供一鍵開啟 `/smc_backtest`、`/orb_backtest`、`/history`、`/live` 與 `/orb_terminal`。

![系統主控台操作畫面](images/dashboard_snapshot.png)
*▲ 系統主控台（`/`）：一覽 Shioaji 連線狀態、各週期（`1K`～`1D`）最新同步時間與快捷入口。*

### 2.2 歷史資料查詢與結構分析 (`/history`)
用於人工核對資料缺漏與指標計算結果：
1. **查詢條件**：選擇合約（`TXFR1`）、週期（`1k` / `5k` / `15k` / `60k` / `1d`）、日期區間與盤別過濾（`全部` / `日盤` / `夜盤`）。
2. **技術指標與結構疊加開關**：
   - `成交量`、`MA5 / 20 / 60`、`VWAP`（按日/夜盤別重置）
   - `SMC FVG`、`SMC OB`、`ORB 開盤區間`（可切換 `15m` / `30m`）
3. **互動檢視**：支援滑鼠懸停 OHLCV HUD、重設視角 (`Fit`)，以及可排序分頁的 OHLCV 歷史明細表（點擊任一列可定位圖表標記）。

![歷史資料查詢與結構分析畫面](images/history_explorer_snapshot.png)
*▲ 歷史資料查詢與結構分析（`/history`）：疊加成交量、MA5/20/60、盤別重置 VWAP 與 SMC OB 區塊檢視。*

---

## 📡 3. OB 觸及即時雷達：回測 (`/smc_backtest`) 與即時終端 (`/live`)

OB 觸及即時雷達（核心引擎位於 `app/strategy/ob_radar_backtest.py` 與 `app/realtime/ob_radar_live.py`）嚴格遵守**零未來函數**原則，同時支援多空雙向與日/夜全盤。

### 3.1 三大實戰模型比較

| 策略模型 | 代碼 | 核心觸發邏輯 | 預設風報比 (TP1 / TP2) |
| :--- | :--- | :--- | :--- |
| ⭐ **高勝率共振 (S+/A)** | `resonance` | `60K` 收盤順 `EMA20` ＋ `60K` 24 根 DR 折溢價區或未緩解 OB ＋ `5K` Galen Woods PA（`TBF` / `Pinbar` / `Engulfing`）；同時踩中 OB 且位於折溢價區評為 `S+`，其餘為 `A` 級 | `1:1.5 / 1:2.0` |
| 🛡️ **左側 OB POI 掛單** | `left_poi` | 依 `1D > 60K > 15K > 5K` 優先序監控未緩解 OB，價格回踩至 OB **50% 中軸 (`mean_threshold`)** 且未擊穿止損立即限價進場 | `1:2.0 / 1:3.0` |
| ⚡ **右側 OB 突破確認** | `right_confirm` | 近 `N` 根（預設 `6` 根）`5K` 曾觸及未緩解 OB 後，等待 `5K` 收盤突破 OB 邊緣並收同向 K 棒再順勢進場 | `1:2.0 / 1:3.0` |

### 3.2 共用風控與出場機制
- **前一日 1D 趨勢順勢濾網**：嚴格讀取前一個已收盤日線（`date < current_trading_date`），僅在 `Close >= 20MA >= 60MA` 時放行多單（空單反向），完全杜絕偷看當日日線。
- **三種停利出場 (`exit_mode`)**：
  - `split_tp`（預設）：觸及 `TP1` 先平倉 50% 口數（若僅 1 口則全平），同時**立即將止損移至進場成本價 (BE 保本)**，剩餘口數追蹤 `TP2`。
  - `tp1_only` / `tp2_only`：單一目標全平，可搭配 `breakeven_rr` 達標後移保本。
- **持倉模式 (`holding_mode`)**：`day_trade`（日盤 `13:45` / 夜盤 `05:00` 強制平倉）或 `swing`（可留倉並設定 `max_hold_days`）。

### 3.3 回測操作 (`/smc_backtest`)
1. 在左側選擇「**單模式精測**」或「**三模式一鍵對比**」，設定合約（`MTX`/`TX`）、交易時段（`全盤`/`僅日盤`/`僅夜盤`）與交易方向（`多空雙向`/`純多`/`純空`）。
2. 設定模型專屬參數（例如共振評級門檻、PA 過濾、ATR 停損緩衝倍數 `0.8`，或左/右側 OB 監控週期與回溯 K 數）與資金風控。
3. 執行後檢視排行榜、9 項 KPI（總收益率、勝率、TP1/TP2 達標率、PF、Sharpe、MaxDD）、淨值／水下回撤圖，以及「PA 型態／週期拆解表」；**點擊交易日誌任一列即可開啟 `/trade_detail` 深度覆盤**。
4. 系統會將合約、初始資金、風險比例、最大口數與滑價自動儲存至 `localStorage`（`ob_radar_futures_prefs_v1`），與 `/live` 終端共用同步。

![OB 觸及即時雷達三模型回測對比畫面](images/smc_backtest_snapshot.png)
*▲ OB 觸及即時雷達回測（`/smc_backtest`）：三模式一鍵對比排行榜與同基準資產淨值走勢疊加。*

![SMC / OB 單筆交易深度覆盤畫面](images/trade_detail_snapshot.png)
*▲ 單筆交易深度覆盤（`/trade_detail`）：由回測交易日誌點擊進入，並列呈現 `1K` LTF 與 `5K` HTF 進出場結構、OB／FVG 與 TP/SL 價位線。*

### 3.4 即時交易終端 (`/live`)
1. **多週期自動暖機**：啟動重播、模擬看盤或 Shioaji 實盤時，後端會自動預載起點前 **21 天** 日內 K 線（5K/15K/60K）與 **120 天** 已收盤 1D 日線，確保 60K EMA20、DR 區間與 1D 趨勢濾網一開盤即準確就緒。
2. **頂部 1D & 60K 雷達 HUD**：即時呈現前日 1D 收盤 / 20MA / 60MA 多空排列、濾網啟用狀態、60K EMA20、24 根 DR 折價 (`Discount`) / 溢價 (`Premium`) 區間，以及 5K 成型中預警橫幅。
3. **精簡控制列 ＋「⚙️ 策略與風控設定」彈窗**：
   - 可指定一個**主模式**（負責模擬交易與口數計算），同時自由開關三個模型（`共振` / `左側POI` / `右側突破`）同步監控（各模型獨立追蹤已觸發 OB，互不搶單阻塞）。
   - 開啟「**🤖 自動跟單主模式**」後，當主模式正式訊號出現且目前無持倉時會自動建倉；預設則彈出確認視窗由人工點擊「✅ 一鍵模擬進場」。
4. **2x2 四宮格圖表**：
   - `1K`：微觀走勢 ＋ 最近未緩解 OB 50% 中軸參考線 ＋ 模擬持倉線（Entry / SL / TP1 / TP2）。
   - `5K`：Galen Woods PA 標記（`TBF` / `Pinbar` / `Engulfing`）＋ 確認訊號箭頭 ＋ 5K OB 帶與 50% 中軸 ＋ 持倉線。
   - `15K`：中期未緩解 15K OB 帶與 50% 中軸。
   - `60K`：60K EMA20 曲線 ＋ 24 根 DR High / Mid / Low ＋ 60K OB ＋ 1D OB ＋ 前日高/低點（`PDH` / `PDL`）。
5. **底部三欄面板**：模擬交易管理中心（支援 TP1 減碼保本與稅費試算）、活躍 OB 雷達清單（可按 `1D`/`60K`/`15K`/`5K` 篩選）與實時信號通知牆。

![OB 觸及即時雷達三模型即時終端畫面](images/smc_terminal_snapshot.png)
*▲ OB 觸及即時雷達即時終端（`/live`）：頂部 1D & 60K 雷達 HUD（含 5K 成型預警）與 2x2 四宮格（`1K`/`5K`/`15K`/`60K`）歷史重播畫面。*

#### 混合精準觸發機制 (`/live`)

```mermaid
flowchart TD
    Tick["收到新 Tick / 1K 更新 5K K棒"] --> LeftPOI{"左側 POI 已啟用？"}
    LeftPOI -- "價格觸及 OB 50% 中軸且未破 SL" --> Confirm["發出正式進場訊號 (realtime_touch)"]
    Tick --> Forming{"共振 / 右側突破在 5K 成型中符合條件？"}
    Forming -- "是" --> PreAlert["頂部 HUD 與通知牆亮出「⏳ 盤中預警」(不消耗 OB)"]
    Tick --> BarClose{"該根 5K 收盤確認？"}
    BarClose -- "是，評估剛收盤 5K" --> ConfirmClose["發出正式進場訊號 (bar_close)"]
    Confirm --> Exec{"自動跟單主模式已開啟？"}
    ConfirmClose --> Exec
    Exec -- "是 (且符合主模式/無持倉)" --> AutoTrade["自動建立模擬倉位並追蹤 TP1/BE/TP2"]
    Exec -- "否" --> Modal["彈出「一鍵模擬進場」確認視窗"]
```

---

## 🎯 4. ORB 開盤區間突破：回測優化 (`/orb_backtest`) 與即時終端 (`/orb_terminal`)

ORB 策略在每個交易時段開盤後收集前 `N` 分鐘（預設 15 分鐘：日盤 `08:45-09:00`、夜盤 `15:00-15:15`）的最高價與最低價建立開盤軌道，於 1K 收盤突破軌道並通過 **6 大過濾管道**後進場。

### 4.1 三套一鍵預設方案

| 預設方案 | 時段 | 開盤區間 | 目標 RR | 停損模式 | 特色說明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 👑 **日盤 15m 黃金推薦** (`day15_gold`) | 僅日盤 | `15` 分鐘 | `3.0` | `atr_dynamic` (1.5x ATR14) | 啟用前 4 項濾網（量比 1.5x、日盤動能 0.05%、VWAP、延伸保護），追求高盈虧比主升段 |
| 🛡️ **穩健 30m 防守** (`day30_defensive`) | 僅日盤 | `30` 分鐘 | `1.5` | `range_edge` | 啟用量比 1.2x、動能 0.03%、VWAP、延伸保護與 **#6 開盤區間結構 (`0.3~2.5x ATR`)** |
| 🌙 **日夜盤全時段平衡** (`both_balanced`) | 全盤 | `15` 分鐘 | `2.0` | `bar_extreme` | 日夜盤雙向捕捉，兼顧交易頻率與明確 K 棒極值防守 |

### 4.2 6 大突破過濾管道 (`app/strategy/orb_filters.py`)

| 編號 | 濾網名稱 | 核心判斷邏輯 |
| :--- | :--- | :--- |
| **1** | 成交量突波 (`VolumeSpikeFilter`) | 突破 1K 成交量 $\ge$ 過去 `vol_ma_period`（預設 20 根）均量的 `vol_spike_ratio` 倍 |
| **2** | 動能門檻 (`MomentumFilter`) | 突破 K 棒順向幅度 $\ge$ 日盤門檻（預設 `0.05%`）或夜盤門檻（預設 `0.03%`） |
| **3** | VWAP 均價順勢 (`VWAPFilter`) | 嚴格按日/夜盤別重置計算當盤 VWAP；做多須 `Close >= VWAP`，做空須 `Close <= VWAP` |
| **4** | 過度延伸保護 (`OverExtensionFilter`) | 突破距離不可同時超過 `2.0x ATR` 或 `1.5x ORB 區間寬度`，防範追高殺低 |
| **5** | Price Action K 線型態 (`PriceActionFilter`) | 實體佔比須 $\ge$ `min_body_ratio`（排除十字星），且反向影線不得超過實體的 `max_shadow_ratio` 倍 |
| **6** | 開盤區間結構 (`OpeningRangeStructureFilter`) | 開盤區間寬度須落在 `min_range_atr_mult` ~ `max_range_atr_mult` 倍 ATR 之間，過窄或過寬皆跳過 |

> [!TIP]
> **濾網攔截後同盤允許重試 (`retry_after_filter_reject`)**：開啟時，若第一次突破遭濾網攔截，同盤後續 1K 棒仍可繼續等待合格突破；關閉時，第一次突破若被擋即鎖定該盤不再進場。

### 4.3 四大停損計算模式 (`sl_mode`)

| 停損模式 | 計算方式（皆受 `min_sl_points` 最低保護點數下限約束，預設 20 點） |
| :--- | :--- |
| `atr_dynamic` | $\text{Risk} = \max(\text{min\_sl\_points},\ \text{ATR} \times \text{orb\_atr\_multiplier})$ |
| `bar_extreme` | 做多設於突破 1K 棒低點（`entry - k_low`）；做空設於突破 1K 棒高點（`k_high - entry`） |
| `range_edge` | 做多設於開盤上軌減緩衝點（`orb_high - ticks`）；做空設於下軌加緩衝點（`orb_low + ticks`） |
| `fixed_points` | 固定風險點數（`fixed_sl_points`，預設 30 點） |

### 4.4 回測與參數最佳化 (`/orb_backtest`)
- **4 大工作區頁籤**：
  1. **資金曲線與濾網診斷**：淨值曲線、水下回撤 (%) 與「6 大濾網攔截漏斗長條圖」。
  2. **多維度績效拆解**：分年度、分月度、日盤 vs 夜盤、做多 vs 做空、出場原因統計。
  3. **參數最佳化器**：勾選網格維度（上限 240 組），後端以多核心並行運算並依 `Calmar Ratio` 等目標排序，點擊「**套用並回測**」可將冠軍參數直接寫入介面並同步至終端。
  4. **成交明細流水帳**：支援依盤別/方向/盈虧篩選，**點擊任一列即可開啟 `/orb_trade_detail` 檢視進場當下 6 大濾網實測數值與 K 線圖**。

![ORB 策略量化回測與參數優化畫面](images/orb_backtest_snapshot.png)
*▲ ORB 策略量化回測與參數優化（`/orb_backtest`）：一鍵預設方案、8 項核心 KPI 與資金淨值曲線。*

![ORB 單筆交易深度覆盤與 6 大濾網驗證畫面](images/orb_trade_detail_snapshot.png)
*▲ ORB 單筆交易深度覆盤（`/orb_trade_detail`）：呈現進場當下 6 大濾網實際通過／攔截數值與 `1K` 突破明細（ORB High/Low、入場、止損與止盈線）。*

### 4.5 即時交易終端 (`/orb_terminal`)
- **雙向同步 (`orb_strategy_prefs_v1`)**：在 `/orb_backtest` 套用預設或最佳化結果後，打開 `/orb_terminal` 會自動帶入相同參數；於終端「⚙️ 完整風控與 6 大濾網設定」彈窗修改後亦會同步回寫。
- **頂部 ORB & 6 大濾網即時診斷列**：即時顯示當盤允許狀態、ORB 高低與寬度/ATR 比、VWAP 位置、ATR/量比/動能遙測，以及 6 顆濾網即時指示燈（灰=關閉、青=監控中、綠=通過、紅=攔截）。
- **60/40 圖表配置**：左側 60% 為 `1K` 主圖（動態 ORB 虛線→實線軌道、**盤別重置 VWAP 虛線**、突破放行與濾網攔截標記、十字游標連動 HUD）；右側 40% 為 `5K` 與 `15K` 趨勢對照圖（皆含成交量柱狀圖）。
- **1K 收盤確認與模擬交易**：1K 成型中衝破軌道先亮盤中預警；待 1K 收盤跑完 6 大濾網，通過即彈窗確認（或開啟「🤖 自動跟單」自動建倉），遭攔截則於通知牆列出具體失敗原因並依重試開關決定鎖定或續監。
- **即時逐筆成交 (Time & Sales)**：底部中欄顯示逐筆外盤/內盤、點差、每秒筆數 (`T/s`) 與大單標記（支援 `全部` / `≥5口` / `≥10口` 過濾）。

![ORB 開盤區間突破即時終端畫面](images/orb_terminal_snapshot.png)
*▲ ORB 即時交易終端（`/orb_terminal`）：頂部 ORB 與 6 大濾網診斷列、左側 `1K` 主圖（含 ORB 軌道與盤別重置 VWAP）及右側 `5K`/`15K` 趨勢對照。*

---

## 🛡️ 5. 台指期合約規格、風控公式與常見問題排錯

### 5.1 合約規格與交易成本
回測引擎與兩大即時終端的模擬交易皆採用一致的台指期成本模型：

| 合約代碼 | 名稱 | 每點價值 | 單邊手續費 | 期交稅率（雙邊各自計算） | 最低保證金參考 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `MTX` | 小型台指期貨 | 50 元 / 點 | 20 元 / 口 | 0.002% (`0.00002`) | 50,000 元（保底 1 口檢查基準） |
| `TX` | 台股期貨 (大台) | 200 元 / 點 | 50 元 / 口 | 0.002% (`0.00002`) | 200,000 元（保底 1 口檢查基準） |

### 5.2 動態風控算口數公式
依據帳戶當前淨值 (`Capital`) 與單筆風險比率 (`Risk Pct`，建議設在 `0.5% ~ 1.0%`) 計算建議口數：

$$\text{Lots} = \left\lfloor \frac{\text{Capital} \times \text{Risk Pct}}{\text{Risk Points} \times \text{Point Value}} \right\rfloor$$

- **OB 雷達 (`split_tp` 兩段分批模式)**：建議口數會優先取偶數（至少 2 口，或受 `max_lots` 上限約束），以利 TP1 平半移保本、剩餘口數追蹤 TP2。
- **ORB 策略 (`force_min_lot`)**：當計算口數小於 1 口但資金大於保底基準時，若開啟 `force_min_lot` 則以 1 口進場；同時受 `max_lots`（`0` 代表不限）封頂。
- **當沖強制平倉**：日盤於 `13:45`（終端即時評估 `13:44+`）平倉、夜盤於 `05:00`（終端 `04:59+`）平倉，杜絕隔夜或跨盤跳空風險。

### 5.3 常見問題排錯 (FAQ)

| 問題現象 | 可能原因 | 解決方式 |
| :--- | :--- | :--- |
| 點擊「啟動 Shioaji 實盤」跳出未登入錯誤 | `.env` 尚未填入有效 `SHIOAJI_API_KEY` 與 `SHIOAJI_SECRET_KEY` | 檢查 `.env` 憑證後重啟 `start.bat`；若只需覆盤可先使用「歷史行情重播」或「模擬看盤」 |
| 歷史重播提示「所選日期無行情數據」 | 所選日期為休市日，或資料庫 `futures1k` 尚未同步該日資料 | 使用終端日期選擇器預設帶入的最新交易日，或回主控台 `/` 執行資料同步 |
| `start.bat` 啟動時顯示 Port 8000 被佔用 | 上次伺服器未正常關閉 | `start.bat` 會自動執行 `taskkill` 清理佔用程序；若仍失敗請以系統管理員身分執行或手動關閉舊 Python 程序 |
| WebSocket 顯示斷線重連中 | 伺服器重啟中或網路中斷 | 前端內建每 5 秒自動重連機制；若正在重播請於連線恢復後重新點擊啟動重播 |
| 在回測頁改了參數，終端沒有帶入 | 兩頁需在同一瀏覽器（同 Origin）開啟且未清除網站資料 | 先於回測頁點擊一次預設方案或執行回測（觸發寫入 `localStorage`），再開啟或重新整理終端分頁 |
| K 線時間顯示與台灣時間不符 | 瀏覽器所在作業系統時區非 UTC+8 | 本系統已於前端強制套用 `Asia/Taipei` 解析與格式化，請確認系統時間準確並重新整理頁面 |
