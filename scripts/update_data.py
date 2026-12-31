#!/usr/bin/env python3
"""
讀取 watchlist.json，自動從 TWSE（上市）/ TPEx（上櫃）更新 data.json
（含休市判斷、近 5 日法人、近 60 日股價與 MA20/MA60、自動偵測上市上櫃）。
僅使用 Python 標準函式庫。
"""
import json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHLIST_PATH = os.path.join(ROOT_DIR, "watchlist.json")
DATA_PATH = os.path.join(ROOT_DIR, "data.json")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; TWStockDashboardBot/1.0)"}


def fetch_json(url, timeout=25):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="ignore"))


def to_float(v):
    if v is None:
        return None
    s = str(v).replace(",", "").replace("+", "").strip()
    if s in ("", "-", "--", "---", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def to_int(v):
    f = to_float(v)
    return int(round(f)) if f is not None else None


def roc_mmdd(s):
    d = "".join(ch for ch in str(s or "") if ch.isdigit())
    return f"{d[-4:-2]}/{d[-2:]}" if len(d) >= 7 else None


def load_watchlist(existing_data):
    raw_items = []
    if os.path.exists(WATCHLIST_PATH):
        with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if isinstance(doc, dict):
            raw_items = doc.get("stocks", [])
        elif isinstance(doc, list):
            raw_items = doc
    if not raw_items:
        raw_items = existing_data.get("watchlist") or list(existing_data.get("stocks", {}).keys())

    normalized = []
    seen = set()
    for item in raw_items:
        if isinstance(item, str):
            code = item.strip()
            entry = {"code": code, "name": "", "market": ""}
        elif isinstance(item, dict):
            code = str(item.get("code", "")).strip()
            entry = {
                "code": code,
                "name": str(item.get("name", "")).strip(),
                "market": str(item.get("market", "")).strip().upper(),
            }
        else:
            continue
        if not code or code in seen:
            continue
        seen.add(code)
        normalized.append(entry)
    return normalized


def fetch_stock_day_series(code, market, months):
    """Fetch closing prices for TWSE or TPEx, auto-detecting if market is blank."""
    def _try_twse():
        pts = []
        title_name = ""
        for ym in months:
            res = fetch_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?response=json&date={ym}&stockNo={code}")
            if isinstance(res, dict) and res.get("title") and not title_name:
                parts = str(res["title"]).split()
                if len(parts) >= 3:
                    title_name = parts[2]
            for row in (res.get("data") or []):
                p = to_float(row[6])
                if p and p > 0:
                    pts.append({"date": row[0][4:], "close": int(p) if p.is_integer() else round(p, 2)})
            time.sleep(0.15)
        return pts, title_name

    def _try_tpex():
        pts = []
        title_name = ""
        for ym in months:
            ym_tp = f"{ym[:4]}/{ym[4:6]}/01"
            res = fetch_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?code={code}&date={ym_tp}&response=json")
            tables = res.get("tables") or []
            if tables and tables[0].get("title") and not title_name:
                parts = str(tables[0]["title"]).split()
                if len(parts) >= 3:
                    title_name = parts[2]
            rows_sd = tables[0].get("data", []) if tables else []
            for row in rows_sd:
                p = to_float(row[6])
                if p and p > 0:
                    pts.append({"date": row[0][4:], "close": int(p) if p.is_integer() else round(p, 2)})
            time.sleep(0.15)
        return pts, title_name

    # Try hinted market first, then automatically fall back to the other exchange if empty or unreachable
    order = [("TPEX", _try_tpex), ("TWSE", _try_twse)] if market == "TPEX" else [("TWSE", _try_twse), ("TPEX", _try_tpex)]
    for mkt, fn in order:
        try:
            pts, name = fn()
            if pts:
                if market and market != mkt:
                    print(f"[INFO] {code} 自動由 {market} 切換至 {mkt} 取得收盤資料")
                return pts, mkt, name
        except Exception as e:
            print(f"[WARN] {code} {mkt} lookup failed: {e}", file=sys.stderr)
    return [], (market or "TWSE"), ""


def main():
    if os.path.exists(DATA_PATH):
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {"stocks": {}}

    existing_stocks = data.get("stocks", {})
    watchlist = load_watchlist(data)
    target_codes = [w["code"] for w in watchlist]
    if not target_codes:
        print("[WARN] watchlist.json is empty, aborting.", file=sys.stderr)
        return

    # Retain only stocks listed in watchlist.json (handles deletions cleanly)
    stocks = {c: existing_stocks.get(c, {}) for c in target_codes}
    has_new_stock = any(not existing_stocks.get(c) or not existing_stocks[c].get("price") for c in target_codes)
    watchlist_changed = (
        [w["code"] for w in (data.get("watchlist") or [])] != target_codes
    )

    tz_tw = timezone(timedelta(hours=8))
    now_tw = datetime.now(tz_tw)
    ymd = now_tw.strftime("%Y%m%d")

    # 1. 檢查今日 T86 法人資料（休市日若無新增股票，直接保留前一日快照）
    t86_ok = False
    t86 = None
    try:
        t86 = fetch_json(f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&date={ymd}&selectType=ALLBUT0999")
        t86_ok = isinstance(t86, dict) and t86.get("stat") == "OK"
    except Exception as e:
        print(f"[WARN] T86 unreachable: {e}", file=sys.stderr)

    if not t86_ok and not has_new_stock and not watchlist_changed:
        print(f"[INFO] {ymd} 休市或尚未公布法人資料，保留既有快照。")
        return

    if t86_ok:
        t86_date = roc_mmdd(t86.get("date"))
        if t86_date:
            data["instDate"] = t86_date
        for row in t86.get("data", []):
            code = str(row[0]).strip()
            if code not in stocks:
                continue
            st = stocks[code]
            f_lot = round(to_int(row[4]) / 1000) if len(row) > 4 and to_int(row[4]) is not None else None
            t_lot = round(to_int(row[10]) / 1000) if len(row) > 10 and to_int(row[10]) is not None else None
            d_lot = round(to_int(row[11]) / 1000) if len(row) > 11 and to_int(row[11]) is not None else None
            if f_lot is not None:
                st["foreignShares"] = f_lot
            if t_lot is not None:
                st["trustShares"] = t_lot
            if d_lot is not None:
                st["dealerShares"] = d_lot
            if t86_date:
                st["instDate"] = t86_date
                fl = st.setdefault("dailyFlow", [])
                entry = {"date": t86_date, "foreign": f_lot or 0, "trust": t_lot or 0, "dealer": d_lot or 0}
                idx = next((i for i, x in enumerate(fl) if x.get("date") == t86_date), -1)
                if idx >= 0:
                    fl[idx] = entry
                else:
                    fl.append(entry)
                st["dailyFlow"] = fl[-5:]

    # 2. 更新當月＋前三個月收盤價與 60 日均線（若有新增股票，假日也會抓取歷史收盤價）
    months = []
    cur = now_tw.replace(day=1)
    for _ in range(4):
        months.append(cur.strftime("%Y%m01"))
        cur = (cur - timedelta(days=1)).replace(day=1)
    months.reverse()

    updated_watchlist = []
    for w in watchlist:
        code = w["code"]
        st = stocks[code]
        should_fetch = t86_ok or not st.get("price") or not st.get("history60D")
        detected_market = w["market"]
        detected_name = w["name"] or st.get("name") or ""
        if should_fetch:
            try:
                pts, detected_market, api_name = fetch_stock_day_series(code, w["market"], months)
                if not detected_name and api_name:
                    detected_name = api_name
                if pts:
                    closes = [x["close"] for x in pts]
                    out = []
                    for i in range(len(pts)):
                        ma20 = round(sum(closes[i - 19 : i + 1]) / 20, 1) if i >= 19 else None
                        ma60 = round(sum(closes[i - 59 : i + 1]) / 60, 1) if i >= 59 else None
                        out.append({"date": pts[i]["date"], "close": pts[i]["close"], "ma20": ma20, "ma60": ma60})
                    st["history60D"] = out[-60:]
                    last = out[-1]
                    st["price"] = last["close"]
                    if len(out) >= 2:
                        prev_p = out[-2]["close"]
                        chg = round(last["close"] - prev_p, 2)
                        st["change"] = chg
                        st["changePct"] = round((chg / prev_p) * 100, 2) if prev_p else 0
                    if last["ma20"]:
                        st["ma20"] = last["ma20"]
                    if last["ma60"]:
                        st["ma60"] = last["ma60"]
                        st["bias60Pct"] = round(((last["close"] - last["ma60"]) / last["ma60"]) * 100, 2)
                    data["closeDate"] = last["date"]
            except Exception as e:
                print(f"[WARN] STOCK_DAY {code}: {e}", file=sys.stderr)

        st["name"] = detected_name or code
        st["market"] = detected_market or "TWSE"
        updated_watchlist.append({"code": code, "name": st["name"], "market": st["market"]})

    # 3. 更新融資融券（僅上市 TWSE；上櫃保留既有或後續擴充）
    if t86_ok:
        try:
            mg = fetch_json(f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json&date={ymd}&selectType=STOCK")
            if isinstance(mg, dict) and mg.get("stat") == "OK":
                m_date = roc_mmdd(mg.get("date"))
                if m_date:
                    data["marginDate"] = m_date
                rows = mg["tables"][1].get("data", []) if len(mg.get("tables", [])) > 1 else []
                for row in rows:
                    code = str(row[0]).strip()
                    if code not in stocks:
                        continue
                    st = stocks[code]
                    m_prev, m_bal, m_lim = to_int(row[5]), to_int(row[6]), to_int(row[7])
                    s_prev, s_bal = to_int(row[11]), to_int(row[12])
                    if m_bal is not None:
                        st["marginBalance"] = m_bal
                        if m_prev is not None:
                            st["marginDelta"] = m_bal - m_prev
                        if m_lim and m_lim > 0:
                            st["marginUsagePct"] = round((m_bal / m_lim) * 100, 2)
                    if s_bal is not None:
                        st["shortBalance"] = s_bal
                        if s_prev is not None:
                            st["shortDelta"] = s_bal - s_prev
                    if m_date:
                        st["marginDate"] = m_date
        except Exception as e:
            print(f"[WARN] MI_MARGN skipped: {e}", file=sys.stderr)

    data["watchlist"] = updated_watchlist
    data["stocks"] = stocks
    data["updatedAt"] = now_tw.strftime("%Y/%m/%d %H:%M 同步")
    data["source"] = "TWSE / TPEx 官方盤後資料（GitHub Actions 自動更新）"
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"[DONE] Updated {DATA_PATH} ({len(target_codes)} stocks) -> {data['updatedAt']}")


if __name__ == "__main__":
    main()
