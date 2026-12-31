#!/usr/bin/env python3
"""
讀取 watchlist.json，自動從 TWSE（上市）/ TPEx（上櫃）更新 data.json，
並針對新增個股自動呼叫 TWSE/MOPS OpenAPI 抓取 P/E、P/B、殖利率、最新月營收、三率與 EPS，
自動補齊 fundamentals.json（不覆蓋已人工精修的個股卡片）。
僅使用 Python 標準函式庫。
"""
import json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHLIST_PATH = os.path.join(ROOT_DIR, "watchlist.json")
DATA_PATH = os.path.join(ROOT_DIR, "data.json")
FUND_PATH = os.path.join(ROOT_DIR, "fundamentals.json")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; TWStockDashboardBot/1.0)"}


def fetch_json(url, timeout=25):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="ignore"))


def to_float(v):
    if v is None:
        return None
    s = str(v).replace(",", "").replace("+", "").replace("%", "").strip()
    if s in ("", "-", "--", "---", "N/A", "nan"):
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


def roc_ym_to_ad(s):
    d = "".join(ch for ch in str(s or "") if ch.isdigit())
    if len(d) >= 5:
        y = int(d[:-2]) + 1911
        m = d[-2:]
        return f"{y}/{m}", f"{str(y)[-2:]}/{m}"
    return "", ""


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
    """Fetch closing prices for TWSE or TPEx, auto-falling back across markets if empty/unreachable."""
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
            time.sleep(0.12)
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
            time.sleep(0.12)
        return pts, title_name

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


def fetch_twse_openapi_maps():
    """Load TWSE OpenAPI revenue, income statement, and EPS lookup dicts keyed by stock code."""
    maps = {"rev": {}, "inc": {}, "eps": {}}
    endpoints = [
        ("rev", "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"),
        ("rev", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"),
        ("inc", "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci"),
        ("eps", "https://openapi.twse.com.tw/v1/opendata/t187ap14_L"),
        ("eps", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap14_O"),
    ]
    for key, url in endpoints:
        try:
            rows = fetch_json(url, timeout=25)
            if isinstance(rows, list):
                for row in rows:
                    c = str(row.get("公司代號", "")).strip()
                    if c and c not in maps[key]:
                        maps[key][c] = row
        except Exception as e:
            print(f"[WARN] OpenAPI {key} ({url}) skipped: {e}", file=sys.stderr)
    return maps


def build_auto_fundamental(code, st, api_maps, updated_at):
    """Create a complete, crash-free fundamentals.json record from official TWSE/MOPS OpenAPI data."""
    name = st.get("name") or code
    market = st.get("market") or "TWSE"
    market_zh = "上櫃" if market == "TPEX" else "上市"
    price = st.get("price") or 0
    change = st.get("change") or 0
    change_pct = st.get("changePct") or 0
    pe = st.get("pe") or 0
    pb = st.get("pb") or 0
    div_yield = st.get("dividendYield") or 0
    ma20 = st.get("ma20")
    ma60 = st.get("ma60")
    bias60 = st.get("bias60Pct")

    rev_row = api_maps["rev"].get(code) or {}
    inc_row = api_maps["inc"].get(code) or {}
    eps_row = api_maps["eps"].get(code) or {}

    industry_raw = str(rev_row.get("產業別") or eps_row.get("產業別") or "台股自選標的").strip()
    industry = f"{market_zh}{industry_raw}・自動同步基本面"

    rev_ym_ad, rev_ym_short = roc_ym_to_ad(rev_row.get("資料年月", ""))
    rev_k = to_float(rev_row.get("營業收入-當月營收"))
    rev_yi = round(rev_k / 100000, 2) if rev_k else 0
    rev_yoy = round(to_float(rev_row.get("營業收入-去年同月增減(%)")) or 0, 2)
    cum_yoy = round(to_float(rev_row.get("累計營業收入-前期比較增減(%)")) or 0, 2)

    inc_y = str(inc_row.get("年度") or eps_row.get("年度") or "").strip()
    inc_q = str(inc_row.get("季別") or eps_row.get("季別") or "").strip()
    q_label = f"{(int(inc_y) + 1911) % 100}Q{inc_q}" if inc_y.isdigit() and inc_q else "最新季"

    s_rev = to_float(inc_row.get("營業收入")) or to_float(eps_row.get("營業收入")) or 0
    s_gp = to_float(inc_row.get("營業毛利（毛損）淨額")) or to_float(inc_row.get("營業毛利（毛損）")) or 0
    s_op = to_float(inc_row.get("營業利益（損失）")) or to_float(eps_row.get("營業利益")) or 0
    s_pretax = to_float(inc_row.get("稅前淨利（淨損）")) or 0
    s_net = to_float(inc_row.get("本期淨利（淨損）")) or to_float(eps_row.get("稅後淨利")) or 0

    gm = round((s_gp / s_rev) * 100, 2) if s_rev > 0 and s_gp else 0
    om = round((s_op / s_rev) * 100, 2) if s_rev > 0 and s_op else 0
    nm = round((s_net / s_rev) * 100, 2) if s_rev > 0 and s_net else 0
    core_pct = round(min(100, max(0, (s_op / s_pretax) * 100))) if s_pretax > 0 and s_op else 90
    eps_cum = to_float(eps_row.get("基本每股盈餘(元)")) or 0
    eps_ttm = round(price / pe, 2) if pe > 0 and price > 0 else eps_cum

    f_lot = st.get("foreignShares") or 0
    t_lot = st.get("trustShares") or 0
    d_lot = st.get("dealerShares") or 0
    inst_sum = f_lot + t_lot + d_lot
    inst_date = st.get("instDate") or "最新"
    m_bal = st.get("marginBalance") or 0
    m_delta = st.get("marginDelta") or 0
    m_usage = st.get("marginUsagePct") or 0
    s_bal = st.get("shortBalance") or 0
    s_delta = st.get("shortDelta") or 0
    m_date = st.get("marginDate") or "最新"
    daily_flow = (st.get("dailyFlow") or [{"date": inst_date, "foreign": f_lot, "trust": t_lot, "dealer": d_lot}])[-5:]

    # Rule-based score & traffic light
    score = 60
    if rev_yoy >= 20: score += 10
    elif rev_yoy > 0: score += 5
    elif rev_yoy < -10: score -= 5
    if gm >= 35: score += 8
    elif gm >= 20: score += 4
    if 0 < pe <= 18: score += 8
    elif pe > 40: score -= 5
    if bias60 is not None:
        if bias60 > 0: score += 5
        elif bias60 <= -15: score -= 5
    score = max(35, min(95, score))
    signal = "green" if score >= 75 else ("yellow" if score >= 55 else "red")
    ma_signal = "yellow" if bias60 is None else ("green" if bias60 > 0 else ("red" if bias60 <= -15 else "yellow"))
    ma_status = "均線計算中" if ma60 is None else (f"站上季線 {ma60:,.1f}" if (bias60 or 0) > 0 else f"季線下方 {ma60:,.1f}（負乖離 {bias60}%）")

    m_sign = "+" if m_delta >= 0 else ""
    s_sign = "+" if s_delta >= 0 else ""
    cash_div = round(price * div_yield / 100, 2) if price > 0 and div_yield > 0 else 0

    pros = [
        f"{rev_ym_ad or '最新'} 月營收 {rev_yi} 億元（年增 {'+' if rev_yoy >= 0 else ''}{rev_yoy}%），累計年增 {'+' if cum_yoy >= 0 else ''}{cum_yoy}%。" if rev_yi > 0 else f"已由 watchlist.json 自動納入每日 22:00 盤後追蹤。",
        f"{q_label} 累計毛利率 {gm}%、營益率 {om}%、淨利率 {nm}%，EPS {eps_cum} 元。" if s_rev > 0 else f"最新收盤價 {price:,.2f} 元，持續自動更新 60 日均線。",
        f"最新三大法人合計 {'+' if inst_sum >= 0 else ''}{inst_sum:,} 張（外資 {'+' if f_lot >= 0 else ''}{f_lot:,}、投信 {'+' if t_lot >= 0 else ''}{t_lot:,}）。"
    ]
    cons = [
        f"目前股價位於季線（{ma60}）下方，負乖離 {bias60}%。" if (bias60 is not None and bias60 < 0) else "須留意短線漲幅擴大與高檔震盪風險。",
        f"本益比 {pe} 倍，處於相對偏高區間，追高安全邊際較低。" if pe > 35 else f"殖利率約 {div_yield}%，若以純領息為主建議評估配息穩定度。",
        "此卡由官方 OpenAPI 自動生成，歷史 12 月營收曲線與法人 2027E 預估可後續人工擴充。"
    ]

    return {
        "code": code,
        "name": name,
        "industry": industry,
        "autoGenerated": True,
        "price": price,
        "change": change,
        "changePct": change_pct,
        "dividendYield": div_yield,
        "cashDividend": cash_div,
        "pe": pe,
        "medianPe5Y": pe or 15,
        "epsTTM": eps_ttm,
        "grossMargin": gm,
        "operatingMargin": om,
        "latestMonth": rev_ym_ad or "最新",
        "latestRevenue": rev_yi,
        "latestYoY": rev_yoy,
        "score": score,
        "signal": signal,
        "signalTitle": f"官方 OpenAPI 自動建檔（{q_label} 毛利 {gm}%・P/E {pe}x）" if s_rev > 0 else "官方盤後自動追蹤中（每日 22:00 同步）",
        "qa": {
            "profitable": f"{rev_ym_ad or '最新'} 月營收 {rev_yi} 億元（年增 {'+' if rev_yoy >= 0 else ''}{rev_yoy}%）；{q_label} 累計毛利率 {gm}%、營益率 {om}%、EPS {eps_cum} 元。" if s_rev > 0 else f"最新收盤 {price:,.2f} 元，已自動同步價量與法人籌碼。",
            "valuation": f"最新本益比 {pe} 倍、股價淨值比 {pb} 倍、殖利率 {div_yield}%。" if pe > 0 else f"股價淨值比 {pb} 倍、殖利率 {div_yield}%（本益比更新中）。",
            "strategy": f"目前季線 {ma60}（乖離 {bias60}%），建議搭配三大法人買賣超與 60 日均線支撐觀察。" if ma60 else "建議搭配三大法人與近 60 日股價走勢圖觀察。"
        },
        "kpiTags": {
            "price": {"label": f"殖利率 {div_yield}%（{market_zh}）", "signal": "green" if div_yield >= 3 else "yellow"},
            "revenue": {"label": f"年增 {'+' if rev_yoy >= 0 else ''}{rev_yoy}%" if rev_yi > 0 else "待下期營收公布", "signal": "green" if rev_yoy >= 10 else ("yellow" if rev_yoy >= 0 else "red")},
            "margin": {"label": f"{q_label} 毛利 {gm}%" if gm > 0 else "財報同步中", "signal": "green" if gm >= 30 else ("yellow" if gm >= 15 else "red")},
            "pe": {"label": f"P/E {pe} 倍" if pe > 0 else "本益比暫無", "signal": "green" if (0 < pe <= 18) else ("yellow" if pe <= 35 else "red")}
        },
        "valuationBands": {
            "cheapPe": round(max(8, (pe or 15) * 0.75), 1),
            "cheapPrice": round(price * 0.8),
            "fairPe": round(pe or 15, 1),
            "fairPrice": round(price),
            "expensivePe": round((pe or 15) * 1.25, 1),
            "expensivePrice": round(price * 1.2)
        },
        "monthlyRevenue": [{"month": rev_ym_short or "最新", "revenue": rev_yi, "yoy": rev_yoy}] if rev_yi > 0 else [],
        "quarterlyMargins": [{"quarter": q_label, "gross": gm, "operating": om, "net": nm}] if s_rev > 0 else [],
        "marginComment": f"由 TWSE/MOPS OpenAPI 自動抓取 {q_label} 累計財報三率（毛利 {gm}%、營益 {om}%、淨利 {nm}%）。" if s_rev > 0 else "財報數據將於下次排程自動更新。",
        "pros": pros,
        "cons": cons,
        "chips": {
            "updateDate": updated_at,
            "signal": "green" if inst_sum > 0 else "yellow",
            "signalText": f"三大法人合計 {'+' if inst_sum >= 0 else ''}{inst_sum:,} 張（{inst_date}）",
            "foreignHoldPct": 0,
            "foreign": {"shares": f_lot, "amountYi": round(f_lot * price / 100000, 1), "streak": f"{'買超' if f_lot >= 0 else '賣超'}({inst_date})"},
            "trust": {"shares": t_lot, "amountYi": round(t_lot * price / 100000, 1), "streak": f"{'買超' if t_lot >= 0 else '賣超'}({inst_date})"},
            "dealer": {"shares": d_lot, "amountYi": round(d_lot * price / 100000, 1), "streak": f"{'買超' if d_lot >= 0 else '賣超'}({inst_date})"},
            "total5DShares": sum((d.get("foreign", 0) + d.get("trust", 0) + d.get("dealer", 0)) for d in daily_flow),
            "margin": {
                "balance": m_bal,
                "usagePct": m_usage,
                "change20D": m_delta,
                "shortBalance": s_bal,
                "signal": "yellow" if m_usage > 25 else "green",
                "comment": f"{m_date} 融資餘額 {m_bal:,} 張（單日 {m_sign}{m_delta:,} 張），使用率 {m_usage:.2f}%；融券 {s_bal:,} 張（{s_sign}{s_delta:,}）。" if m_bal > 0 else "融資融券資料由排程自動追蹤更新。"
            },
            "dailyFlow": daily_flow
        },
        "dividendHistory": [],
        "healthMetrics": {
            "roe": 0, "debtRatio": 0, "pledgeRatio": 0,
            "bps": round(price / pb, 2) if pb > 0 and price > 0 else 0,
            "pb": pb,
            "week52Low": 0, "week52High": 0,
            "bigHolderPct": 0, "bigHolder4W": 0, "retail4W": 0
        },
        "extraMetrics": {
            "ma20": ma20, "ma60": ma60, "bias60Pct": bias60, "maSignal": ma_signal, "maStatus": ma_status,
            "forwardEps27": None, "forwardPe27": None, "epsGrowth27Pct": None,
            "consecutiveDivYears": 0, "payoutRatioPct": 0, "divNote": "由官方 OpenAPI 自動同步",
            "ocfNote": f"{q_label} 本業獲利占比約 {core_pct}%" if s_rev > 0 else "價量籌碼自動同步中",
            "alertStatus": "正常交易", "dayTradePct": None,
            "eventNote": f"自動追蹤 {rev_ym_ad or ''} 營收與 {q_label} 財報",
            "maxDrawdown6M": None,
            "rs3MNote": f"季線乖離 {'+' if (bias60 or 0) > 0 else ''}{bias60}%" if bias60 is not None else "均線整理中",
            "epsRev90D": None, "epsRevNote": f"{q_label} 累計 EPS {eps_cum} 元" if eps_cum else "待補建法人共識",
            "coreProfitPct": core_pct, "coreProfitNote": f"本業營業利益占稅前淨利約 {core_pct}%"
        },
        "history60D": st.get("history60D") or [],
        "isTemplate": False
    }


def main():
    data = json.load(open(DATA_PATH, "r", encoding="utf-8")) if os.path.exists(DATA_PATH) else {"stocks": {}}
    fund_doc = json.load(open(FUND_PATH, "r", encoding="utf-8")) if os.path.exists(FUND_PATH) else {"stocks": {}}
    fund_stocks = fund_doc.setdefault("stocks", {})

    existing_stocks = data.get("stocks", {})
    watchlist = load_watchlist(data)
    target_codes = [w["code"] for w in watchlist]
    if not target_codes:
        print("[WARN] watchlist.json is empty, aborting.", file=sys.stderr)
        return

    stocks = {c: existing_stocks.get(c, {}) for c in target_codes}
    has_new_stock = any(
        not existing_stocks.get(c) or not existing_stocks[c].get("price") or c not in fund_stocks
        for c in target_codes
    )
    watchlist_changed = [w["code"] for w in (data.get("watchlist") or [])] != target_codes

    tz_tw = timezone(timedelta(hours=8))
    now_tw = datetime.now(tz_tw)
    ymd = now_tw.strftime("%Y%m%d")
    ym_cur = now_tw.strftime("%Y%m01")
    updated_at = now_tw.strftime("%Y/%m/%d %H:%M 同步")

    # 1. T86 法人資料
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
            if f_lot is not None: st["foreignShares"] = f_lot
            if t_lot is not None: st["trustShares"] = t_lot
            if d_lot is not None: st["dealerShares"] = d_lot
            if t86_date:
                st["instDate"] = t86_date
                fl = st.setdefault("dailyFlow", [])
                entry = {"date": t86_date, "foreign": f_lot or 0, "trust": t_lot or 0, "dealer": d_lot or 0}
                idx = next((i for i, x in enumerate(fl) if x.get("date") == t86_date), -1)
                if idx >= 0: fl[idx] = entry
                else: fl.append(entry)
                st["dailyFlow"] = fl[-5:]

    # 2. 60 日收盤價與 MA20/MA60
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
                    if last["ma20"]: st["ma20"] = last["ma20"]
                    if last["ma60"]:
                        st["ma60"] = last["ma60"]
                        st["bias60Pct"] = round(((last["close"] - last["ma60"]) / last["ma60"]) * 100, 2)
                    data["closeDate"] = last["date"]
            except Exception as e:
                print(f"[WARN] STOCK_DAY {code}: {e}", file=sys.stderr)

        # Fetch BWIBBU valuation (P/E, P/B, Yield) for TWSE stocks when missing or daily update
        if (detected_market or "TWSE") == "TWSE" and (should_fetch or not st.get("pe")):
            try:
                bw = fetch_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU?response=json&date={ym_cur}&stockNo={code}")
                if bw.get("data"):
                    last_bw = bw["data"][-1]
                    dy = to_float(last_bw[1])
                    pe_v = to_float(last_bw[3])
                    pb_v = to_float(last_bw[4])
                    if dy is not None: st["dividendYield"] = dy
                    if pe_v is not None: st["pe"] = pe_v
                    if pb_v is not None: st["pb"] = pb_v
                time.sleep(0.1)
            except Exception as e:
                print(f"[WARN] BWIBBU {code} skipped: {e}", file=sys.stderr)

        st["name"] = detected_name or code
        st["market"] = detected_market or "TWSE"
        updated_watchlist.append({"code": code, "name": st["name"], "market": st["market"]})

    # 3. 融資融券（TWSE）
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
                        if m_prev is not None: st["marginDelta"] = m_bal - m_prev
                        if m_lim and m_lim > 0: st["marginUsagePct"] = round((m_bal / m_lim) * 100, 2)
                    if s_bal is not None:
                        st["shortBalance"] = s_bal
                        if s_prev is not None: st["shortDelta"] = s_bal - s_prev
                    if m_date: st["marginDate"] = m_date
        except Exception as e:
            print(f"[WARN] MI_MARGN skipped: {e}", file=sys.stderr)

    # 4. 自動補齊或更新 autoGenerated 的 fundamentals.json 條目（不覆蓋人工精修卡片）
    need_fund_codes = [c for c in target_codes if (c not in fund_stocks) or fund_stocks[c].get("autoGenerated")]
    fund_changed = False
    if need_fund_codes:
        print(f"[INFO] Fetching TWSE/MOPS OpenAPI fundamentals for: {need_fund_codes}")
        api_maps = fetch_twse_openapi_maps()
        for c in need_fund_codes:
            fund_stocks[c] = build_auto_fundamental(c, stocks[c], api_maps, updated_at)
            fund_changed = True

    data["watchlist"] = updated_watchlist
    data["stocks"] = stocks
    data["updatedAt"] = updated_at
    data["source"] = "TWSE / TPEx 官方盤後資料（GitHub Actions 自動更新）"
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    if fund_changed:
        fund_doc["_comment"] = "個股基本面、營收、三率與分析文案設定檔。新加入 watchlist.json 的股票會由 GitHub Actions 自動抓取 TWSE/MOPS OpenAPI 補齊（autoGenerated: true），不覆蓋人工精修卡片！"
        with open(FUND_PATH, "w", encoding="utf-8") as f:
            json.dump(fund_doc, f, ensure_ascii=False, indent=2)
        print(f"[DONE] Auto-populated fundamentals.json for {need_fund_codes}")

    print(f"[DONE] Updated {DATA_PATH} ({len(target_codes)} stocks) -> {updated_at}")


if __name__ == "__main__":
    main()
