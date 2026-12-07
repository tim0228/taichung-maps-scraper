# 台中五期／七期重劃區爬蟲 — 漏洞修補與電腦關機雲端自動執行指南

## 一、本次修補的漏洞與強化重點

1. **單一公司網站卡死漏洞（嚴格 15 秒強制逾時跳過）**
   - **原版問題**：`requests.get(..., timeout=(5, 7))` 只是「單次封包間隔逾時」而非「總時間上限」，遇到慢速滴水網站、無限重導向、超大非網頁檔案（如 PDF／影片）、卡死的 DNS 或 `apparent_encoding` 解析時，會讓整個爬蟲永久卡住。
   - **修補後**：
     - 內層採用串流讀取（`stream=True`）、512 KB 大小上限、最多 5 次重導向、跳過非網頁副檔名／社群網址，並以動態剩餘秒數限制總掃描時間在 14 秒內。
     - 外層再加上 `asyncio.wait_for(..., timeout=15.0)` 與 `ThreadPoolExecutor` 的 15 秒硬性強制逾時，**無論遇到任何卡死網站，滿 15 秒立即跳過並標記已掃描，絕不拖慢或卡住後續廠商**。
2. **Google Maps 單店直達分支無保護**：為 `elif "/maps/place/" in page.url:` 補上完整 `try/except`，避免單筆異常導致整支程式崩潰。
3. **Playwright 崩潰與斷線復原**：每 20 組重開分頁、每 60 組重啟整個 Chromium 釋放記憶體；遇到 `TargetClosedError` 或載入逾時會自動重啟瀏覽器並繼續執行。
4. **Email 解析雜訊清理**：過濾 `%20`、`3d` URL 編碼前綴與圖片/系統佔位網域（如 `sentry.io`、`wixpress.com`、`2x.png`）。
5. **確保 5 個 Gmail 帳號每天早上 9 點持續自動發信**：
   - 完整保留原本雲端資料夾與檔案名稱：
     - 五期：`商家名單爬蟲_台中五期與西區/即時進度備份.csv`、`已完成關鍵字紀錄.txt`
     - 七期：`商家名單爬蟲_台中七期重劃區/七期_即時進度備份_含Email.csv`、`七期_已完成關鍵字紀錄.txt`
   - 雲端同步採用「**就地更新原檔案 ID**（`files.update`）」與暫存檔原子替換，不破壞您現有 5 個 Google 帳號的 Google Apps Script 讀取與分流機制。

---

## 二、讓「電腦關機後」依然在雲端自動執行（GitHub Actions 免費排程）

免費版 Google Colab 在電腦關機或瀏覽器關閉後必定斷線（這是 Colab 本身的限制）。若要 **電腦完全關機也能 24 小時定時在雲端自動爬蟲並寫回 Google Drive**，請依以下 4 步設定（全程免費）：

### 步驟 1：建立 Google Cloud 服務帳戶（讓雲端機器有權限讀寫您的兩個資料夾）
1. 前往 Google Cloud Console（https://console.cloud.google.com/）建立或選擇一個專案。
2. 在左側選單「API 和服務（APIs & Services）→ 已啟用的 API 和服務（Enabled APIs & services）」啟用 **Google Drive API**。
3. 前往「IAM 與管理（IAM & Admin）→ 服務帳戶（Service Accounts）」建立一個服務帳戶（例如 `taichung-scraper`），點進該帳戶的「金鑰（Keys）→ 新增金鑰（Add Key）→ 建立新金鑰（Create new key）→ JSON」，下載 JSON 檔案。
4. 複製該服務帳戶的 Email（格式類似 `taichung-scraper@xxx.iam.gserviceaccount.com`）。

### 步驟 2：將 Google Drive 兩個資料夾共用給該服務帳戶
1. 打開您的 Google 雲端硬碟（Google Drive）。
2. 對 `商家名單爬蟲_台中五期與西區` 與 `商家名單爬蟲_台中七期重劃區` 這兩個資料夾，分別點選「共用（Share）」→ 貼上剛才的服務帳戶 Email → 權限選 **編輯者（Editor）** → 送出。

### 步驟 3：上傳本專案至 GitHub 私人儲存庫（Private Repository）
1. 在 GitHub 建立一個 **Private** Repository，將 `taichung-maps-scraper` 資料夾內所有檔案（含 `.github/workflows/cloud_scraper.yml`）上傳上去。
2. 進入該 Repo 的「Settings → Secrets and variables → Actions → New repository secret」：
   - Name 填入：`GDRIVE_SERVICE_ACCOUNT_JSON`
   - Secret 貼上：步驟 1 下載的整份 JSON 檔內容。

### 步驟 4：開始自動運作（電腦可隨時關機）
- **自動排程**：已設定於台灣時間每天 `01:00`、`07:00`、`13:00`、`19:00` 自動啟動雲端執行（每次單區最多跑 300 分鐘後安全存檔退出，確保在早上 9 點 Gmail 發信前將最新名單寫回 `即時進度備份.csv`）。
- **手動立即執行**：也可在 GitHub Repo 的「Actions → Taichung Cloud Scraper (5qi & 7qi) → Run workflow」手動選擇跑 `5qi`、`7qi` 或 `both`。
