# 個股體質儀表板（`tw-stock-health-dashboard`）

## 如何自行增減自選股（免改 HTML、免重新打包）
1. 在 GitHub repo 首頁點開 **`watchlist.json`**。
2. 點擊右上角 **鉛筆圖示（Edit this file）**。
3. 在 `stocks` 陣列中新增或刪除一筆股票（`market` 可填 `"TWSE"` 上市或 `"TPEX"` 上櫃，也可只寫代號例如 `"2317"`，腳本會自動偵測）。
4. 點右上角 **Commit changes...** 存檔。
5. **GitHub Actions 會自動觸發**，約 1 分鐘後完成抓取並更新 `data.json` 與線上網頁！

## 排程更新時間
- 平日晚間 **22:00（台灣時間）** 自動抓取 TWSE / TPEx 最新收盤價、60 日均線、三大法人與融資融券。
