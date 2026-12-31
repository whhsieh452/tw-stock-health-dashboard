# 個股體質儀表板（`tw-stock-health-dashboard`）

## 三檔分離架構（`index.html` 從此固定不動！）
| 檔案 | 用途 | 誰來更新 |
| :--- | :--- | :--- |
| **`watchlist.json`** | 追蹤的股票代號清單（新增／刪除後自動觸發排程） | 你在 GitHub 網頁編輯 |
| **`fundamentals.json`** | 個股基本面、12 月營收、8 季三率與三大優勢／風險文案 | 需要的時候編輯此檔即可，**不用重傳 `index.html`** |
| **`data.json`** | 每日收盤價、60 日均線、三大法人、融資融券 | GitHub Actions 平日晚間 22:00 自動更新 |
| **`index.html`** | 網頁介面殼（自動讀取以上三個 JSON） | 固定不動（除非未來想改版面） |

## 怎麼新增或刪除股票
1. 在 GitHub repo 首頁點開 **`watchlist.json`** → 右上角 **鉛筆圖示（Edit）**。
2. 新增或刪除一筆（如 `{ "code": "2317", "name": "鴻海" }`，不填 `market` 也能自動偵測上市／上櫃）。
3. 點 **Commit changes...** 存檔，約 1 分鐘後自動生效！
