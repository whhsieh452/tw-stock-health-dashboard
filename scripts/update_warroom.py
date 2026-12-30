#!/usr/bin/env python3
"""
台股籌碼戰情室 — 全自動盤後數據更新引擎 (Pure Python 3 Stdlib)
每日平日 21:00 (UTC+8 / GitHub Actions UTC 13:00) 自動執行：
1. 檢查證交所今日是否開盤（休市直接安全結束，不覆寫舊資料）
2. 抓取 TWSE / TPEX / TAIFEX / TDCC / Yahoo Finance (SOX, TSM ADR, USD/TWD, OTC)
3. 重算 15 項排行榜、12 訊號跨榜共振與次日勝率追蹤、8 因子大盤多空溫度總分、
   產業四象限、處置出關倒數與量化五力評分
4. 更新根目錄 data.json、data/cache_20d.json 與 data/resonance_history.json
"""

import csv
import datetime as dt
import http.client
import io
import json
import math
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_JSON = os.path.join(ROOT_DIR, 'data.json')
CACHE_20D_PATH = os.path.join(ROOT_DIR, 'data', 'cache_20d.json')
RES_HIST_PATH = os.path.join(ROOT_DIR, 'data', 'resonance_history.json')
TDCC_HIST_PATH = os.path.join(ROOT_DIR, 'data', 'tdcc_history.json')

TZ_TW = dt.timezone(dt.timedelta(hours=8))
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'

# 2026-2027 Taiwan Stock Market Holidays (for disposition countdown)
TW_HOLIDAYS = {
    dt.date(2026, 12, 25),
    dt.date(2027, 1, 1),
    dt.date(2027, 2, 4), dt.date(2027, 2, 5), dt.date(2027, 2, 8),
    dt.date(2027, 2, 9), dt.date(2027, 2, 10), dt.date(2027, 2, 11), dt.date(2027, 2, 12),
    dt.date(2027, 2, 28), dt.date(2027, 3, 1),
    dt.date(2027, 4, 2), dt.date(2027, 4, 5),
    dt.date(2027, 5, 1), dt.date(2027, 6, 9), dt.date(2027, 9, 15),
    dt.date(2027, 10, 10), dt.date(2027, 10, 11),
}

IND_MAP = {
    '01': '水泥工業', '02': '食品工業', '03': '塑膠工業', '04': '紡織纖維',
    '05': '電機機械', '06': '電器電纜', '08': '玻璃陶瓷', '09': '造紙工業',
    '10': '鋼鐵工業', '11': '橡膠工業', '12': '汽車工業', '14': '建材營造',
    '15': '航運業',   '16': '觀光餐旅', '17': '金融保險', '18': '貿易百貨',
    '20': '其他',     '21': '化學工業', '22': '生技醫療', '23': '油電燃氣',
    '24': '半導體業', '25': '電腦週邊', '26': '光電業',   '27': '通信網路',
    '28': '電子零組件', '29': '電子通路', '30': '資訊服務', '31': '其他電子',
    '32': '文化創意', '33': '農業科技', '35': '綠能環保', '36': '數位雲端',
    '37': '運動休閒', '38': '居家生活'
}

FLAGSHIP_ETFS = [
    ('0050', '元大台灣50', '市值型'),
    ('006208', '富邦台50', '市值型'),
    ('0056', '元大高股息', '高股息'),
    ('00878', '國泰永續高股息', '高股息'),
    ('00919', '群益台灣精選高息', '高股息'),
    ('00929', '復華台灣科技優息', '高股息'),
    ('00940', '元大台灣價值高息', '高股息'),
    ('00713', '元大台灣高息低波', '高股息'),
    ('00939', '統一台灣高息動能', '高股息'),
    ('00631L', '元大台灣50正2', '槓桿型'),
    ('00632R', '元大台灣50反1', '反向型'),
    ('00981A', '主動統一台股增長', '主動型'),
]


def to_float(v, default=0.0):
    if v is None:
        return default
    s = str(v).replace(',', '').replace('+', '').replace('%', '').strip()
    if s in ('', '-', '--', '---', 'N/A', 'NaN', 'null', 'None'):
        return default
    try:
        return float(s)
    except Exception:
        return default


def http_get(url, timeout=25, retries=2, encoding=None, insecure=False):
    ctx = ssl._create_unverified_context() if insecure else ssl.create_default_context()
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': UA,
                'Accept': 'application/json, text/plain, */*',
                'Accept-Language': 'zh-TW,zh;q=0.9,en-US;q=0.8',
                'Connection': 'close',
            })
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                try:
                    raw = resp.read()
                except http.client.IncompleteRead as ir:
                    raw = ir.partial
                    if not raw:
                        raise
            if encoding:
                return raw.decode(encoding, errors='ignore')
            return raw
        except Exception as e:
            if i == retries:
                print(f'[WARN] fetch failed: {url[:85]} -> {e}')
                return None
            time.sleep(1.5 * (i + 1))


def fetch_json(url, timeout=25, retries=2, insecure=False):
    raw = http_get(url, timeout=timeout, retries=retries, insecure=insecure)
    if not raw:
        return None
    try:
        return json.loads(raw.decode('utf-8-sig', errors='ignore'))
    except Exception as e:
        print(f'[WARN] json decode failed: {url[:85]} -> {e}')
        return None


def fetch_yahoo_quote(symbol):
    """Fetch last close & daily % change from Yahoo Finance chart API (free, no key)."""
    enc = urllib.parse.quote(symbol, safe='')
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{enc}?range=5d&interval=1d'
    d = fetch_json(url, timeout=15, retries=1)
    if not d:
        return None
    try:
        res = d['chart']['result'][0]
        closes = [c for c in res['indicators']['quote'][0]['close'] if c is not None]
        if len(closes) >= 2:
            cur, prev = float(closes[-1]), float(closes[-2])
            chg = cur - prev
            pct = (chg / prev * 100.0) if prev else 0.0
            return {'close': cur, 'prev': prev, 'chg': chg, 'chgPct': pct}
        elif len(closes) == 1:
            return {'close': float(closes[0]), 'prev': float(closes[0]), 'chg': 0.0, 'chgPct': 0.0}
    except Exception:
        pass
    return None


def fetch_taifex_openapi_fx():
    """Fetch official CBC/TAIFEX USD/TWD daily FX rates (fast 8KB JSON)."""
    rows = fetch_json('https://openapi.taifex.com.tw/v1/DailyForeignExchangeRates', timeout=15, retries=1, insecure=True)
    if isinstance(rows, list) and len(rows) >= 2:
        try:
            cur_r, prev_r = rows[-1], rows[-2]
            cur = to_float(cur_r.get('USD/NTD'))
            prev = to_float(prev_r.get('USD/NTD'))
            if cur > 20 and prev > 20:
                chg = cur - prev
                return {'date': str(cur_r.get('Date', '')), 'close': round(cur, 3), 'chg': chg}
        except Exception as e:
            print(f'[WARN] TAIFEX FX parse error: {e}')
    return None


def fetch_taifex_pc_ratio():
    """Fetch latest TXO Put/Call Ratio (TAIFEX OpenAPI primary -> CSV fallback)."""
    api_rows = fetch_json('https://openapi.taifex.com.tw/v1/PutCallRatio', timeout=15, retries=1, insecure=True)
    if isinstance(api_rows, list) and api_rows:
        try:
            last = api_rows[-1]
            pcr = to_float(last.get('PutCallRatio'))
            if pcr > 0:
                return {'date': str(last.get('Date', '')), 'pcRatio': round(pcr, 2)}
        except Exception:
            pass
    raw = http_get('https://www.taifex.com.tw/cht/3/pcRatioDown', timeout=20, retries=1, insecure=True)
    if not raw:
        return None
    try:
        text = raw.decode('big5', errors='ignore')
        rows = list(csv.reader(io.StringIO(text)))
        for row in rows[1:4]:
            if len(row) >= 7 and re.match(r'^\d{4}/\d{1,2}/\d{1,2}', row[0].strip()):
                return {'date': row[0].strip(), 'pcRatio': round(to_float(row[6]), 2)}
    except Exception as e:
        print(f'[WARN] TAIFEX pcRatio parse error: {e}')
    return None


def fetch_taifex_futures_oi(target_date_str):
    """Fetch Foreign/Trust/Dealer TAIEX Futures OI (exact-date CSV primary -> OpenAPI OpenInterest(Net) fallback)."""
    ymd = target_date_str.replace('-', '/')
    ymd_compact = ymd.replace('/', '')
    url = f'https://www.taifex.com.tw/cht/3/futContractsDateDown?queryStartDate={ymd}&queryEndDate={ymd}'
    raw = http_get(url, timeout=20, retries=1, insecure=True)
    if raw:
        try:
            text = raw.decode('big5', errors='ignore')
            out = {}
            for row in csv.reader(io.StringIO(text)):
                if len(row) >= 14 and row[1].strip() == '臺股期貨':
                    who = row[2].strip()
                    net_oi = int(round(to_float(row[13])))
                    if '外資' in who:
                        out['foreign'] = net_oi
                    elif '投信' in who:
                        out['trust'] = net_oi
                    elif '自營' in who:
                        out['dealer'] = net_oi
            if 'foreign' in out and (out['foreign'] != 0 or out.get('trust', 0) != 0):
                return out
        except Exception as e:
            print(f'[WARN] TAIFEX futures CSV parse error: {e}')
    api_rows = fetch_json(
        'https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate',
        timeout=20, retries=1, insecure=True
    )
    if isinstance(api_rows, list) and api_rows:
        try:
            out = {}
            for row in api_rows:
                if str(row.get('Date', '')).strip() != ymd_compact:
                    continue
                cname = str(row.get('ContractCode', '') or row.get('商品名稱', '')).strip()
                if cname == '臺股期貨':
                    who = str(row.get('Item', '') or row.get('身份別', ''))
                    net_oi = int(round(to_float(row.get('OpenInterest(Net)', row.get('多空淨額口數', 0)))))
                    if '外資' in who or 'Foreign' in who:
                        out['foreign'] = net_oi
                    elif '投信' in who or 'Trust' in who:
                        out['trust'] = net_oi
                    elif '自營' in who or 'Dealer' in who:
                        out['dealer'] = net_oi
            if 'foreign' in out and (out['foreign'] != 0 or out.get('trust', 0) != 0):
                return out
        except Exception:
            pass
    return None


def fetch_tpex_index(target_ymd):
    """Fetch official TPEX OTC Index close & daily change from TPEX OpenAPI."""
    rows = fetch_json('https://www.tpex.org.tw/openapi/v1/tpex_index', timeout=15, retries=2)
    if isinstance(rows, list) and rows:
        match = None
        for r in rows:
            if str(r.get('Date', '')).strip() == target_ymd:
                match = r
                break
        if match is None:
            match = rows[-1]
        cl = to_float(match.get('Close'))
        chg = to_float(match.get('Change'))
        if cl > 0:
            prev = cl - chg
            pct = round(chg / prev * 100.0, 2) if prev > 0 else 0.0
            return {'close': round(cl, 2), 'chg': round(chg, 2), 'chgPct': pct}
    return None


def fetch_tdcc_latest_map():
    """Fetch latest weekly TDCC 1-5 equity dispersion CSV and parse into compact dict."""
    raw = http_get('https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5', timeout=30, retries=1, insecure=True)
    if not raw or len(raw) < 10000:
        return None, None
    try:
        text = raw.decode('utf-8-sig', errors='ignore')
        r = csv.reader(io.StringIO(text))
        next(r, None)
        by_code = {}
        dt_raw = ''
        for row in r:
            if len(row) < 6:
                continue
            d, code, lvl, cnt, sh, pct = row[0].strip(), row[1].strip(), row[2].strip(), row[3].strip(), row[4].strip(), row[5].strip()
            if not re.match(r'^\d{4}$', code) or code.startswith('00'):
                continue
            if not dt_raw and len(d) == 8 and d.isdigit():
                dt_raw = f'{d[:4]}/{d[4:6]}/{d[6:8]}'
            rec = by_code.setdefault(code, [0.0, 0, 0.0, 0.0, 0])
            try:
                lv = int(lvl)
                c_i = int(cnt.replace(',', ''))
                p_f = float(pct.replace(',', ''))
            except Exception:
                continue
            if lv == 15:
                rec[0] = round(p_f, 2)
                rec[1] = c_i
                rec[2] = round(rec[2] + p_f, 2)
            elif lv in (12, 13, 14):
                rec[2] = round(rec[2] + p_f, 2)
            elif 1 <= lv <= 5:
                rec[3] = round(rec[3] + p_f, 2)
            elif lv == 17:
                rec[4] = c_i
        if dt_raw and len(by_code) >= 500:
            return dt_raw, by_code
    except Exception as e:
        print(f'[WARN] TDCC parse error: {e}')
    return None, None


def parse_roc_date(s):
    s = str(s).strip().replace('/', '')
    if len(s) == 7 and s.isdigit():
        return dt.date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7]))
    return None


def tdays_after(d1, d2):
    if d2 < d1:
        return -1
    cur, cnt = d1 + dt.timedelta(days=1), 0
    while cur <= d2:
        if cur.weekday() < 5 and cur not in TW_HOLIDAYS:
            cnt += 1
        cur += dt.timedelta(days=1)
    return cnt


def next_tday(d):
    cur = d + dt.timedelta(days=1)
    while cur.weekday() >= 5 or cur in TW_HOLIDAYS:
        cur += dt.timedelta(days=1)
    return cur


def calc_streak(days_arr):
    s = 0
    for v in days_arr:
        if v > 0:
            s += 1
        else:
            break
    return s


def main():
    now_tw = dt.datetime.now(TZ_TW)
    explicit_ymd = os.environ.get('TARGET_DATE', '').replace('-', '').replace('/', '').strip()
    for i, a in enumerate(sys.argv[1:]):
        if a == '--date' and i + 2 <= len(sys.argv) - 1:
            explicit_ymd = sys.argv[i + 2].replace('-', '').replace('/', '')

    updated_at = now_tw.strftime('%Y/%m/%d %H:%M')

    # Load previous data.json as safe fallback baseline
    prev_data = {}
    if os.path.exists(DATA_JSON):
        with open(DATA_JSON, 'r', encoding='utf-8') as f:
            prev_data = json.load(f)

    # 1. Verify trading day via TWSE MI_INDEX (with 0-rows holiday gate + auto-backtrack if Actions delayed past midnight)
    def extract_close_rows(mi_obj):
        tbs = (mi_obj or {}).get('tables', [])
        for tb in tbs:
            if '每日收盤行情' in str(tb.get('title', '')):
                return tb.get('data', [])
        return tbs[8].get('data', []) if len(tbs) >= 9 else []

    if explicit_ymd:
        probe_dates = [dt.datetime.strptime(explicit_ymd, '%Y%m%d').date()]
    else:
        probe_dates = [now_tw.date() - dt.timedelta(days=k) for k in range(5)]

    mi_idx, close_rows, ref_dt = None, [], None
    for cand_dt in probe_dates:
        if not explicit_ymd and (cand_dt.weekday() >= 5 or cand_dt in TW_HOLIDAYS):
            continue
        cand_ymd = cand_dt.strftime('%Y%m%d')
        cand_mi = fetch_json(
            f'https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={cand_ymd}&type=ALLBUT0999&response=json'
        )
        cand_rows = extract_close_rows(cand_mi) if (cand_mi and cand_mi.get('stat') == 'OK') else []
        if len(cand_rows) >= 500:
            mi_idx, close_rows, ref_dt = cand_mi, cand_rows, cand_dt
            break
        print(f'[INFO] 探測 {cand_dt.strftime("%Y/%m/%d")} 無收盤資料 (close_rows={len(cand_rows)} < 500)...')
        if explicit_ymd:
            break
        time.sleep(0.4)

    if not ref_dt or len(close_rows) < 500:
        print(f'[INFO] 非台灣股市開盤交易日或盤後資料尚未公布，略過更新並保留原 data.json。')
        return

    target_ymd = ref_dt.strftime('%Y%m%d')
    date_slash = ref_dt.strftime('%Y/%m/%d')
    md_str = ref_dt.strftime('%m/%d')
    if not explicit_ymd and prev_data.get('date') == date_slash and (prev_data.get('sentiment', {}).get('foreignFuturesOi', 0) != 0):
        print(f'[INFO] 最新已公布交易日 {date_slash} 已是最新狀態，略過重複更新。')
        return
    print(f'=== 台股籌碼戰情室自動更新 ({date_slash}, run at {updated_at} UTC+8) ===')
    data_health = {'twse': 'ok', 'tpex': 'degraded', 'taifex': 'fallback', 'fx': 'fallback', 'tdcc': 'cached'}

    # 2. Fetch core TWSE & TPEX endpoints
    fmtqik = fetch_json(f'https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={target_ymd}&response=json')
    bfi82u = fetch_json(f'https://www.twse.com.tw/rwd/zh/fund/BFI82U?dayDate={target_ymd}&type=day&response=json')
    daytrade = fetch_json(f'https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?date={target_ymd}&selectType=All&response=json')
    twt93u = fetch_json(f'https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date={target_ymd}&response=json')
    bwibbu = fetch_json('https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL') or []
    twse_basic = fetch_json('https://openapi.twse.com.tw/v1/opendata/t187ap03_L') or []
    twse_rev = fetch_json('https://openapi.twse.com.tw/v1/opendata/t187ap05_L') or []
    twse_notice = fetch_json(f'https://www.twse.com.tw/rwd/zh/announcement/notice?startDate={target_ymd}&endDate={target_ymd}&response=json') or {}
    twse_punish = fetch_json(
        f'https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={(ref_dt - dt.timedelta(days=30)).strftime("%Y%m%d")}&endDate={(ref_dt + dt.timedelta(days=15)).strftime("%Y%m%d")}&response=json'
    ) or {}
    etf_nav = fetch_json('https://mis.twse.com.tw/stock/data/all_etf.txt', insecure=True) or {}

    tpex_quotes = fetch_json('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes', timeout=20, retries=2) or []
    if isinstance(tpex_quotes, list) and len(tpex_quotes) >= 200:
        data_health['tpex'] = 'ok'
        time.sleep(0.3)
        tpex_3inst = fetch_json('https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading', timeout=20, retries=1) or []
        time.sleep(0.3)
        tpex_margin = fetch_json('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance', timeout=20, retries=1) or []
        time.sleep(0.3)
        tpex_pe = fetch_json('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis', timeout=20, retries=1) or []
        tpex_basic = fetch_json('https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O', timeout=20, retries=1) or []
        tpex_rev = fetch_json('https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O', timeout=20, retries=1) or []
        tpex_punish = fetch_json('https://www.tpex.org.tw/openapi/v1/tpex_disposal_information', timeout=20, retries=1) or []
        tpex_notice = fetch_json('https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_information', timeout=20, retries=1) or []
    else:
        print('[WARN] TPEX OpenAPI 逾時或維護中，自動降級為上市全量模式（不混入過期上櫃報價）。')
        tpex_quotes, tpex_3inst, tpex_margin, tpex_pe = [], [], [], []
        tpex_basic, tpex_rev, tpex_punish, tpex_notice = [], [], [], []

    # Collect last 5 trading days of T86 & MI_MARGN automatically
    t86_5d, margn_5d, chip5d_dates = [], [], []
    probe = ref_dt
    for _ in range(14):
        if len(t86_5d) >= 5:
            break
        if probe.weekday() < 5 and probe not in TW_HOLIDAYS:
            ymd_p = probe.strftime('%Y%m%d')
            t86_d = fetch_json(f'https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd_p}&selectType=ALLBUT0999&response=json', timeout=20, retries=1)
            if t86_d and t86_d.get('stat') == 'OK' and t86_d.get('data'):
                m_d = fetch_json(f'https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={ymd_p}&selectType=ALL&response=json', timeout=20, retries=1)
                t86_5d.append(t86_d)
                margn_5d.append(m_d if (m_d and m_d.get('stat') == 'OK') else None)
                chip5d_dates.append(probe.strftime('%m/%d'))
            time.sleep(0.35)
        probe -= dt.timedelta(days=1)

    if not t86_5d or not margn_5d[0]:
        print('[ERROR] 無法取得當日 T86 或 MI_MARGN，中止更新以保留舊檔。')
        return
    chip5d_dates_asc = list(reversed(chip5d_dates))

    # 3. Parse Company Basic (Issued Shares & Sector)
    basic_map = {}
    for row in twse_basic:
        c = str(row.get('公司代號', '')).strip()
        if not c:
            continue
        cap = to_float(row.get('實收資本額', 0))
        par = to_float(row.get('已發行普通股數或TDR原股發行股數', 0))
        shares = par if par > 0 else (cap / 10.0 if cap > 0 else 0.0)
        ind = IND_MAP.get(str(row.get('產業別', '')).zfill(2), '其他')
        basic_map[c] = {'shares': shares, 'sector': ind, 'market': '上市'}
    for row in tpex_basic:
        c = str(row.get('SecuritiesCompanyCode', row.get('公司代號', ''))).strip()
        if not c:
            continue
        cap = to_float(row.get('Paidin.Capital.NTDollars', row.get('實收資本額', 0)))
        shares = cap / 10.0 if cap > 0 else 0.0
        ind = IND_MAP.get(str(row.get('SecuritiesIndustryCode', row.get('產業別', ''))).zfill(2), '其他')
        basic_map[c] = {'shares': shares, 'sector': ind, 'market': '上櫃'}

    # 4. Parse PE / Yield / PB
    pe_map = {}
    for row in bwibbu:
        c = str(row.get('Code', '')).strip()
        if c:
            pe_map[c] = {'pe': to_float(row.get('PEratio')), 'dy': to_float(row.get('DividendYield')), 'pb': to_float(row.get('PBratio'))}
    for row in tpex_pe:
        c = str(row.get('SecuritiesCompanyCode', '')).strip()
        if c:
            pe_map[c] = {'pe': to_float(row.get('PriceEarningRatio')), 'dy': to_float(row.get('YieldRatio')), 'pb': to_float(row.get('PriceBookRatio'))}

    # 5. Parse Monthly Revenue YoY
    rev_map = {}
    for row in twse_rev:
        c = str(row.get('公司代號', '')).strip()
        if c:
            rev_map[c] = {'revYi': round(to_float(row.get('營業收入-當月營收')) / 1e5, 2), 'yoy': round(to_float(row.get('營業收入-去年同月增減(%)')), 2)}
    for row in tpex_rev:
        c = str(row.get('公司代號', row.get('SecuritiesCompanyCode', ''))).strip()
        if c:
            rev_map[c] = {'revYi': round(to_float(row.get('營業收入-當月營收')) / 1e5, 2), 'yoy': round(to_float(row.get('營業收入-去年同月增減(%)')), 2)}

    # 6. Notice & Punish
    notice_map, punish_map = {}, {}
    for row in twse_notice.get('data', []):
        c = str(row[1]).strip() if len(row) > 1 else ''
        if re.match(r'^\d{4}$', c):
            notice_map[c] = str(row[4]).strip() if len(row) > 4 else '注意股'
    for row in tpex_notice:
        c = str(row.get('SecuritiesCompanyCode', '')).strip()
        if re.match(r'^\d{4}$', c):
            notice_map[c] = str(row.get('TradingInformation', '注意股')).strip()
    for row in twse_punish.get('data', []):
        c = str(row[2]).strip() if len(row) > 2 else ''
        parts = re.split(r'[～~-]', str(row[6]).strip()) if len(row) > 6 else []
        if re.match(r'^\d{4}$', c) and len(parts) == 2:
            sd, ed = parse_roc_date(parts[0]), parse_roc_date(parts[1])
            if sd and ed and sd <= ref_dt <= ed:
                punish_map[c] = str(row[6]).strip()
    for row in tpex_punish:
        c = str(row.get('SecuritiesCompanyCode', '')).strip()
        parts = re.split(r'[～~-]', str(row.get('DispositionPeriod', '')).strip())
        if re.match(r'^\d{4}$', c) and len(parts) == 2:
            sd, ed = parse_roc_date(parts[0]), parse_roc_date(parts[1])
            if sd and ed and sd <= ref_dt <= ed:
                punish_map[c] = str(row.get('DispositionPeriod', '')).strip()

    # 7. Day-trading (TWSE TWTB4U)
    dt_map = {}
    market_dt_val_pct = prev_data.get('kpis', [{}])[-1].get('sub', '')
    dt_pct_val = 30.0
    if daytrade and daytrade.get('tables'):
        try:
            t0 = daytrade['tables'][0].get('data', [])
            if t0 and len(t0[0]) >= 6:
                dt_pct_val = round((to_float(t0[0][3]) + to_float(t0[0][5])) / 2.0, 2)
            elif t0 and len(t0) >= 2:
                dt_pct_val = round(to_float(t0[1][1]), 2)
        except Exception:
            pass
        for row in daytrade['tables'][-1].get('data', []):
            c = str(row[0]).strip()
            if re.match(r'^\d{4}$', c):
                dt_map[c] = to_float(row[3])  # day-trade shares

    # 8. Margin & SBL
    margin_map, margin_5d_map = {}, {}
    m0 = margn_5d[0]
    m_summary_rows = m0['tables'][0]['data']
    twse_margin_prev_k = to_float(m_summary_rows[2][4])
    twse_margin_cur_k = to_float(m_summary_rows[2][5])
    twse_margin_diff_yi = round((twse_margin_cur_k - twse_margin_prev_k) / 1e5, 2)
    twse_margin_bal_yi = round(twse_margin_cur_k / 1e5, 1)
    twse_short_diff = int(round(to_float(m_summary_rows[1][5]) - to_float(m_summary_rows[1][4])))
    twse_short_bal_wan = round(to_float(m_summary_rows[1][5]) / 1e4, 2)
    twse_margin_lots_diff = int(round(to_float(m_summary_rows[0][5]) - to_float(m_summary_rows[0][4])))
    prev_amt_chg_yi, prev_lots_chg = 0.0, 0
    if len(margn_5d) >= 2 and margn_5d[1] and margn_5d[1].get('tables'):
        pm_rows = margn_5d[1]['tables'][0].get('data', [])
        if len(pm_rows) >= 3:
            prev_amt_chg_yi = round((to_float(pm_rows[2][5]) - to_float(pm_rows[2][4])) / 1e5, 2)
            prev_lots_chg = int(round(to_float(pm_rows[0][5]) - to_float(pm_rows[0][4])))
    is_fake_wash = (twse_margin_diff_yi < 0 and twse_margin_lots_diff > 0)
    if is_fake_wash:
        ms_status = '減錢增張（假減肥警訊）' if twse_margin_lots_diff >= 10000 else '減錢增張（微幅假減肥）'
        ms_note = f'{md_str} 融資金額減少 {twse_margin_diff_yi:+.2f} 億但張數反增 {twse_margin_lots_diff:+,d} 張，高價股融資續退、散戶轉進中低價股，籌碼未真正清洗。'
    elif twse_margin_diff_yi > 0 and twse_margin_lots_diff < 0:
        ms_status = '增錢減張（換股偏高價）'
        ms_note = f'{md_str} 融資金額 {twse_margin_diff_yi:+.2f} 億但張數減 {twse_margin_lots_diff:+,d} 張，籌碼向中高價主流股集中。'
    elif twse_margin_diff_yi <= 0 and twse_margin_lots_diff <= 0:
        ms_status = '錢張同減（健康去槓桿）'
        ms_note = f'{md_str} 融資金額 {twse_margin_diff_yi:+.2f} 億、張數 {twse_margin_lots_diff:+,d} 張同步收斂，浮額有效清洗。'
    else:
        ms_status = '錢張同增（散戶追價）'
        ms_note = f'{md_str} 融資金額 {twse_margin_diff_yi:+.2f} 億、張數 {twse_margin_lots_diff:+,d} 張同步增加，留意高檔籌碼凌亂風險。'
    margin_struct = {
        'todayAmtChgYi': twse_margin_diff_yi, 'todayLotsChg': twse_margin_lots_diff,
        'prevDate': chip5d_dates[1] if len(chip5d_dates) >= 2 else '',
        'prevAmtChgYi': prev_amt_chg_yi, 'prevLotsChg': prev_lots_chg,
        'status': ms_status, 'isFakeWash': is_fake_wash, 'note': ms_note,
    }

    for row in m0['tables'][1]['data']:
        c = str(row[0]).strip()
        mp, mc = to_float(row[5]), to_float(row[6])
        sp, sc = to_float(row[11]), to_float(row[12])
        margin_map[c] = {
            'mBal': int(round(mc)), 'mChg': int(round(mc - mp)),
            'sBal': int(round(sc)), 'sChg': int(round(sc - sp)),
            'shortRatio': round(sc / mc * 100.0, 2) if mc >= 200 else 0.0,
        }
    for idx_m, md in enumerate(reversed(margn_5d)):
        if not md or len(md.get('tables', [])) < 2:
            continue
        for row in md['tables'][1]['data']:
            c = str(row[0]).strip()
            mp, mc = to_float(row[5]), to_float(row[6])
            arr = margin_5d_map.setdefault(c, [0] * len(margn_5d))
            arr[idx_m] = int(round(mc - mp))
    for row in tpex_margin:
        c = str(row.get('SecuritiesCompanyCode', '')).strip()
        mp, mc = to_float(row.get('MarginPurchaseBalancePreviousDay')), to_float(row.get('MarginPurchaseBalance'))
        sp, sc = to_float(row.get('ShortSaleBalancePreviousDay')), to_float(row.get('ShortSaleBalance'))
        margin_map[c] = {
            'mBal': int(round(mc)), 'mChg': int(round(mc - mp)),
            'sBal': int(round(sc)), 'sChg': int(round(sc - sp)),
            'shortRatio': round(sc / mc * 100.0, 2) if mc >= 200 else 0.0,
        }

    sbl_map = {}
    sbl_tot_prev, sbl_tot_cur = 0.0, 0.0
    for row in (twt93u or {}).get('data', []):
        c = str(row[0]).strip()
        if not re.match(r'^\d{4}', c):
            continue
        ps, cs = to_float(row[8]), to_float(row[12])
        sbl_tot_prev += ps
        sbl_tot_cur += cs
        sbl_map[c] = {'sblBalLots': int(round(cs / 1000.0)), 'sblChgLots': int(round((cs - ps) / 1000.0))}
    market_sbl_bal_wan = round(sbl_tot_cur / 1e7, 2)
    market_sbl_chg_lots = int(round((sbl_tot_cur - sbl_tot_prev) / 1000.0))

    # 9. Institutional 5D (TWSE) + 1D (TPEX)
    inst_map = {}
    for idx, td in enumerate(t86_5d):
        for row in td.get('data', []):
            c = str(row[0]).strip()
            f_sh, t_sh, d_sh = to_float(row[4]), to_float(row[10]), to_float(row[11])
            rec = inst_map.setdefault(c, {'f5': 0, 't5': 0, 'd5': 0, 'f1': 0, 't1': 0, 'd1': 0, 'fDays': [0]*len(t86_5d), 'tDays': [0]*len(t86_5d)})
            rec['f5'] += f_sh
            rec['t5'] += t_sh
            rec['d5'] += d_sh
            rec['fDays'][idx] = f_sh
            rec['tDays'][idx] = t_sh
            if idx == 0:
                rec['f1'], rec['t1'], rec['d1'] = f_sh, t_sh, d_sh
    for rec in inst_map.values():
        rec['fStreak'] = calc_streak(rec['fDays'])
        rec['tStreak'] = calc_streak(rec['tDays'])
        rec['cStreak'] = calc_streak([rec['fDays'][i] + rec['tDays'][i] for i in range(len(rec['fDays']))])
    for row in tpex_3inst:
        c = str(row.get('SecuritiesCompanyCode', '')).strip()
        f_sh = to_float(row.get('ForeignInvestorsInclude MainlandAreaInvestors-Difference',
                                row.get('Foreign Investors include Mainland Area Investors (Foreign Dealers excluded)-Difference', 0)))
        t_sh = to_float(row.get('SecuritiesInvestmentTrustCompanies-Difference', 0))
        d_sh = to_float(row.get('Dealers-Difference', 0))
        inst_map[c] = {'f5': f_sh, 't5': t_sh, 'd5': d_sh, 'f1': f_sh, 't1': t_sh, 'd1': d_sh,
                       'fDays': [f_sh], 'tDays': [t_sh],
                       'fStreak': 1 if f_sh > 0 else 0, 'tStreak': 1 if t_sh > 0 else 0, 'cStreak': 1 if (f_sh + t_sh) > 0 else 0}

    # 10. Update 20-day closing cache (data/cache_20d.json)
    cache_20d = {}
    if os.path.exists(CACHE_20D_PATH):
        cache_20d = json.load(open(CACHE_20D_PATH, 'r', encoding='utf-8'))
    today_closes = {}
    for row in close_rows:
        c = str(row[0]).strip()
        if re.match(r'^\d{4}$', c) and not c.startswith('00'):
            cl = to_float(row[8])
            if cl > 0:
                today_closes[c] = cl
    cache_20d[target_ymd] = today_closes
    keep_keys = sorted(cache_20d.keys())[-20:]
    cache_20d = {k: cache_20d[k] for k in keep_keys}
    os.makedirs(os.path.dirname(CACHE_20D_PATH), exist_ok=True)
    with open(CACHE_20D_PATH, 'w', encoding='utf-8') as f:
        json.dump(cache_20d, f, ensure_ascii=False)

    price20d_dates = [f'{k[4:6]}/{k[6:8]}' for k in keep_keys]
    hist_closes = {}
    for k in keep_keys:
        for c, cl in cache_20d[k].items():
            hist_closes.setdefault(c, []).append(cl)

    # Rolling 8-week TDCC whale history (auto-fetch latest TDCC 1-5 CSV & persist to data/tdcc_history.json)
    prev_stocks = prev_data.get('stocks', {})
    tdcc_hist = {}
    if os.path.exists(TDCC_HIST_PATH):
        try:
            tdcc_hist = json.load(open(TDCC_HIST_PATH, 'r', encoding='utf-8'))
        except Exception:
            tdcc_hist = {}
    live_tdcc_dt, live_tdcc_map = fetch_tdcc_latest_map()
    if live_tdcc_dt and live_tdcc_map:
        tdcc_hist[live_tdcc_dt] = live_tdcc_map
        keep_tdcc = sorted(tdcc_hist.keys())[-8:]
        tdcc_hist = {k: tdcc_hist[k] for k in keep_tdcc}
        os.makedirs(os.path.dirname(TDCC_HIST_PATH), exist_ok=True)
        with open(TDCC_HIST_PATH, 'w', encoding='utf-8') as f:
            json.dump(tdcc_hist, f, ensure_ascii=False, separators=(',', ':'))
        data_health['tdcc'] = 'ok'
    tdcc_dates_sorted = sorted(tdcc_hist.keys())
    tdcc_date = tdcc_dates_sorted[-1] if tdcc_dates_sorted else prev_data.get('sentiment', {}).get('tdccDate', '2026/12/18')
    tdcc_prev_date = tdcc_dates_sorted[-2] if len(tdcc_dates_sorted) >= 2 else prev_data.get('sentiment', {}).get('tdccPrevDate', '2026/12/11')

    def build_tdcc_obj(code, pst_fallback):
        if not tdcc_dates_sorted:
            return pst_fallback.get('tdcc')
        latest_mp = tdcc_hist.get(tdcc_dates_sorted[-1], {})
        cur = latest_mp.get(code)
        if not cur:
            return pst_fallback.get('tdcc')
        prev_mp = tdcc_hist.get(tdcc_dates_sorted[-2], {}) if len(tdcc_dates_sorted) >= 2 else {}
        prv = prev_mp.get(code, cur)
        t_dates, t_w1000, t_r10, t_holders = [], [], [], []
        for dk in tdcc_dates_sorted:
            rec = tdcc_hist[dk].get(code)
            if rec:
                t_dates.append(dk[5:])
                t_w1000.append(rec[0])
                t_r10.append(rec[3])
                t_holders.append(rec[4])
        streak = 0
        for i in range(len(t_w1000) - 1, 0, -1):
            if t_w1000[i] > t_w1000[i - 1]:
                streak += 1
            else:
                break
        return {
            'w1000Pct': cur[0], 'w1000Cnt': cur[1], 'w400Pct': cur[2], 'r10Pct': cur[3], 'totHolders': cur[4],
            'w1000Chg': round(cur[0] - prv[0], 2), 'w400Chg': round(cur[2] - prv[2], 2),
            'r10Chg': round(cur[3] - prv[3], 2), 'holdersChg': int(cur[4] - prv[4]),
            'trend': {'dates': t_dates, 'w1000': t_w1000, 'r10': t_r10, 'holders': t_holders},
            'accumStreak': streak,
        }

    # 11. Build stock universe (TWSE + TPEX common stocks)
    all_stocks = []
    above_ma20_cnt, total_ma20_cnt = 0, 0

    # Previous day volume map from previous data.json
    prev_vol_lots_map = {c: st.get('volLots', 0) for c, st in prev_stocks.items()}

    for row in close_rows:
        c = str(row[0]).strip()
        if not re.match(r'^\d{4}$', c) or c.startswith('00'):
            continue
        name = str(row[1]).strip()
        vol_sh = to_float(row[2])
        val_ntd = to_float(row[4])
        cl = to_float(row[8])
        if cl <= 0 or vol_sh <= 0:
            continue
        sign_str = str(row[9])
        diff = to_float(row[10])
        if '-' in sign_str:
            diff = -abs(diff)
        prev_cl = cl - diff
        chg_pct = round(diff / prev_cl * 100.0, 2) if prev_cl > 0 else 0.0
        vol_lots = int(round(vol_sh / 1000.0))
        val_yi = round(val_ntd / 1e8, 2)

        b = basic_map.get(c, {'shares': 0, 'sector': '其他', 'market': '上市'})
        shares = b['shares']
        tr_pct = round(vol_sh / shares * 100.0, 2) if shares > 0 else 0.0
        dt_sh = dt_map.get(c, 0.0)
        dt_pct = round(dt_sh / vol_sh * 100.0, 1) if vol_sh > 0 else 0.0

        seq = hist_closes.get(c, [])
        ma20 = round(sum(seq) / len(seq), 2) if len(seq) >= 10 else 0.0
        ma20_bias = round((cl / ma20 - 1.0) * 100.0, 2) if ma20 > 0 else 0.0
        above_ma20 = cl >= ma20 if ma20 > 0 else False
        is_20d_high = (len(seq) >= 15 and cl >= max(seq) and vol_lots >= 1000)
        if ma20 > 0:
            total_ma20_cnt += 1
            if above_ma20:
                above_ma20_cnt += 1

        ins = inst_map.get(c, {'f5': 0, 't5': 0, 'd5': 0, 'f1': 0, 't1': 0, 'd1': 0, 'fDays': [0]*5, 'tDays': [0]*5, 'fStreak': 0, 'tStreak': 0, 'cStreak': 0})
        mg = margin_map.get(c, {'mBal': 0, 'mChg': 0, 'sBal': 0, 'sChg': 0, 'shortRatio': 0.0})
        sbl = sbl_map.get(c, {'sblBalLots': 0, 'sblChgLots': 0})
        pe = pe_map.get(c, {'pe': 0.0, 'dy': 0.0, 'pb': 0.0})
        rv = rev_map.get(c, {'revYi': 0.0, 'yoy': 0.0})
        pst = prev_stocks.get(c, {})

        pv_lots = prev_vol_lots_map.get(c, 0)
        vol_ratio = round(vol_lots / pv_lots, 2) if pv_lots > 0 else 1.0
        trust_cap_pct = round(ins['t5'] / shares * 100.0, 3) if shares > 0 else 0.0
        tdcc_obj = build_tdcc_obj(c, pst)
        f5_yi_v = round(ins['f5'] * cl / 1e8, 2)
        t5_yi_v = round(ins['t5'] * cl / 1e8, 2)
        is_etf_rebal = (f5_yi_v * t5_yi_v < 0 and min(abs(f5_yi_v), abs(t5_yi_v)) >= 15.0)
        etf_rebal_note = '外資與投信 5 日激烈反向對作（≥15 億），疑為高息 ETF 換股期機械式調倉' if is_etf_rebal else ''

        all_stocks.append({
            'code': c, 'name': name, 'market': '上市', 'sector': b['sector'],
            'close': cl, 'chg': round(diff, 2), 'chgPct': chg_pct,
            'volLots': vol_lots, 'prevVolLots': pv_lots, 'volRatio': vol_ratio, 'valYi': val_yi,
            'turnoverPct': tr_pct, 'dayTradePct': dt_pct,
            'ma20': ma20, 'ma20Bias': ma20_bias, 'aboveMa20': above_ma20, 'is20dHigh': is_20d_high,
            'price20d': seq[-20:],
            'f1dLots': int(round(ins['f1'] / 1000.0)), 't1dLots': int(round(ins['t1'] / 1000.0)), 'd1dLots': int(round(ins['d1'] / 1000.0)),
            'f5dYi': round(ins['f5'] * cl / 1e8, 2), 't5dYi': round(ins['t5'] * cl / 1e8, 2), 'd5dYi': round(ins['d5'] * cl / 1e8, 2),
            'f5dLots': int(round(ins['f5'] / 1000.0)), 't5dLots': int(round(ins['t5'] / 1000.0)),
            'fStreak': ins['fStreak'], 'tStreak': ins['tStreak'], 'cStreak': ins['cStreak'],
            'f5dSeries': [int(round(x / 1000.0)) for x in reversed(ins['fDays'])],
            't5dSeries': [int(round(x / 1000.0)) for x in reversed(ins['tDays'])],
            'm5dSeries': margin_5d_map.get(c, [0] * len(chip5d_dates_asc)),
            'mBal': mg['mBal'], 'mChg': mg['mChg'], 'sBal': mg['sBal'], 'sChg': mg['sChg'], 'shortRatio': mg['shortRatio'],
            'sblBalLots': sbl['sblBalLots'], 'sblChgLots': sbl['sblChgLots'],
            'pe': pe['pe'], 'dy': pe['dy'], 'pb': pe['pb'],
            'revYi': rv['revYi'], 'revYoy': rv['yoy'],
            'whalePct': (tdcc_obj['w1000Pct'] if tdcc_obj else pst.get('whalePct', 0.0)),
            'whaleChg': (tdcc_obj['w1000Chg'] if tdcc_obj else pst.get('whaleChg', 0.0)),
            'retailPct': (tdcc_obj['r10Pct'] if tdcc_obj else pst.get('retailPct', 0.0)),
            'holders': (tdcc_obj['totHolders'] if tdcc_obj else pst.get('holders', 0)),
            'holdersChg': (tdcc_obj['holdersChg'] if tdcc_obj else pst.get('holdersChg', 0)),
            'tdcc': tdcc_obj,
            'trustCapPct': trust_cap_pct,
            'isEtfRebal': is_etf_rebal, 'etfRebalNote': etf_rebal_note,
            'isNotice': c in notice_map, 'noticeReason': notice_map.get(c, ''),
            'isPunish': c in punish_map, 'punishPeriod': punish_map.get(c, ''),
        })

    tpex_up, tpex_lu, tpex_down, tpex_ld, tpex_flat = 0, 0, 0, 0, 0
    tpex_val_ntd = 0.0
    for row in tpex_quotes:
        c = str(row.get('SecuritiesCompanyCode', '')).strip()
        if not re.match(r'^\d{4}$', c) or c.startswith('00'):
            continue
        cl = to_float(row.get('Close'))
        diff = to_float(row.get('Change'))
        vol_sh = to_float(row.get('TradingShares'))
        val_ntd = to_float(row.get('TransactionAmount'))
        tpex_val_ntd += val_ntd
        if cl <= 0:
            continue
        prev_cl = cl - diff
        chg_pct = round(diff / prev_cl * 100.0, 2) if prev_cl > 0 else 0.0
        if diff > 0:
            tpex_up += 1
            if chg_pct >= 9.5:
                tpex_lu += 1
        elif diff < 0:
            tpex_down += 1
            if chg_pct <= -9.5:
                tpex_ld += 1
        else:
            tpex_flat += 1
        if vol_sh <= 0:
            continue

        vol_lots = int(round(vol_sh / 1000.0))
        val_yi = round(val_ntd / 1e8, 2)
        b = basic_map.get(c, {'shares': 0, 'sector': '其他', 'market': '上櫃'})
        shares = b['shares']
        tr_pct = round(vol_sh / shares * 100.0, 2) if shares > 0 else 0.0
        ins = inst_map.get(c, {'f5': 0, 't5': 0, 'd5': 0, 'f1': 0, 't1': 0, 'd1': 0, 'fDays': [0], 'tDays': [0], 'fStreak': 0, 'tStreak': 0, 'cStreak': 0})
        mg = margin_map.get(c, {'mBal': 0, 'mChg': 0, 'sBal': 0, 'sChg': 0, 'shortRatio': 0.0})
        pe = pe_map.get(c, {'pe': 0.0, 'dy': 0.0, 'pb': 0.0})
        rv = rev_map.get(c, {'revYi': 0.0, 'yoy': 0.0})
        pst = prev_stocks.get(c, {})
        pv_lots = prev_vol_lots_map.get(c, 0)
        vol_ratio = round(vol_lots / pv_lots, 2) if pv_lots > 0 else 1.0
        tdcc_obj = build_tdcc_obj(c, pst)

        all_stocks.append({
            'code': c, 'name': str(row.get('CompanyName', '')).strip(), 'market': '上櫃', 'sector': b['sector'],
            'close': cl, 'chg': round(diff, 2), 'chgPct': chg_pct,
            'volLots': vol_lots, 'prevVolLots': pv_lots, 'volRatio': vol_ratio, 'valYi': val_yi,
            'turnoverPct': tr_pct, 'dayTradePct': 0.0,
            'ma20': pst.get('ma20', 0.0), 'ma20Bias': 0.0, 'aboveMa20': pst.get('aboveMa20', False), 'is20dHigh': False,
            'price20d': [],
            'f1dLots': int(round(ins['f1'] / 1000.0)), 't1dLots': int(round(ins['t1'] / 1000.0)), 'd1dLots': int(round(ins['d1'] / 1000.0)),
            'f5dYi': round(ins['f5'] * cl / 1e8, 2), 't5dYi': round(ins['t5'] * cl / 1e8, 2), 'd5dYi': round(ins['d5'] * cl / 1e8, 2),
            'f5dLots': int(round(ins['f5'] / 1000.0)), 't5dLots': int(round(ins['t5'] / 1000.0)),
            'fStreak': ins['fStreak'], 'tStreak': ins['tStreak'], 'cStreak': ins['cStreak'],
            'f5dSeries': [int(round(ins['f1'] / 1000.0))], 't5dSeries': [int(round(ins['t1'] / 1000.0))],
            'm5dSeries': [mg['mChg']],
            'mBal': mg['mBal'], 'mChg': mg['mChg'], 'sBal': mg['sBal'], 'sChg': mg['sChg'], 'shortRatio': mg['shortRatio'],
            'sblBalLots': 0, 'sblChgLots': 0,
            'pe': pe['pe'], 'dy': pe['dy'], 'pb': pe['pb'],
            'revYi': rv['revYi'], 'revYoy': rv['yoy'],
            'whalePct': (tdcc_obj['w1000Pct'] if tdcc_obj else pst.get('whalePct', 0.0)),
            'whaleChg': (tdcc_obj['w1000Chg'] if tdcc_obj else pst.get('whaleChg', 0.0)),
            'retailPct': (tdcc_obj['r10Pct'] if tdcc_obj else pst.get('retailPct', 0.0)),
            'holders': (tdcc_obj['totHolders'] if tdcc_obj else pst.get('holders', 0)),
            'holdersChg': (tdcc_obj['holdersChg'] if tdcc_obj else pst.get('holdersChg', 0)),
            'tdcc': tdcc_obj,
            'trustCapPct': 0.0,
            'isEtfRebal': False, 'etfRebalNote': '',
            'isNotice': c in notice_map, 'noticeReason': notice_map.get(c, ''),
            'isPunish': c in punish_map, 'punishPeriod': punish_map.get(c, ''),
        })

    ma20_above_pct = round(above_ma20_cnt / total_ma20_cnt * 100.0, 1) if total_ma20_cnt > 0 else 50.0

    # 12. Compute 15 Core Leaderboards
    top20 = sorted([s for s in all_stocks if s['volLots'] >= 500], key=lambda x: x['turnoverPct'], reverse=True)[:20]
    top20_volsurge = sorted([s for s in all_stocks if s['volLots'] >= 1000 and s['prevVolLots'] >= 50], key=lambda x: x['volRatio'], reverse=True)[:20]
    top20_breakout = sorted([s for s in all_stocks if s['is20dHigh']], key=lambda x: x['chgPct'], reverse=True)[:20]
    top15_cobuy = sorted([s for s in all_stocks if s['f5dYi'] > 0 and s['t5dYi'] > 0], key=lambda x: x['f5dYi'] + x['t5dYi'], reverse=True)[:15]
    top15_streak = sorted([s for s in all_stocks if s['market'] == '上市' and (s['fStreak'] >= 3 or s['tStreak'] >= 3 or s['cStreak'] >= 3)], key=lambda x: x['f5dYi'] + x['t5dYi'], reverse=True)[:15]
    top15_clash = sorted([s for s in all_stocks if (s['f5dYi'] * s['t5dYi']) < 0], key=lambda x: min(abs(x['f5dYi']), abs(x['t5dYi'])), reverse=True)[:15]
    top20_whale = sorted([s for s in all_stocks if s['whalePct'] >= 50], key=lambda x: x['whalePct'], reverse=True)[:20]
    top20_whale_accum = sorted([s for s in all_stocks if s['whaleChg'] > 0], key=lambda x: x['whaleChg'], reverse=True)[:20]
    top20_whale_streak = sorted(
        [s for s in all_stocks if (s.get('tdcc') or {}).get('accumStreak', 0) >= 1],
        key=lambda x: ((x.get('tdcc') or {}).get('accumStreak', 0), x['whaleChg']),
        reverse=True
    )[:20]
    top15_trustcap = sorted([s for s in all_stocks if s['market'] == '上市' and s['trustCapPct'] > 0], key=lambda x: x['trustCapPct'], reverse=True)[:15]
    top20_val = sorted(all_stocks, key=lambda x: x['valYi'], reverse=True)[:20]
    top15_short = sorted([s for s in all_stocks if s['shortRatio'] > 0], key=lambda x: x['shortRatio'], reverse=True)[:15]
    wash_clean = sorted([s for s in all_stocks if s['mChg'] < -50 and (s['f1dLots'] + s['t1dLots']) > 100], key=lambda x: (x['f1dLots'] + x['t1dLots']) * x['close'], reverse=True)[:12]
    wash_risk = sorted([s for s in all_stocks if s['mChg'] > 50 and (s['f1dLots'] + s['t1dLots']) < -100], key=lambda x: abs(x['f1dLots'] + x['t1dLots']) * x['close'], reverse=True)[:12]
    sbl_cover = sorted([s for s in all_stocks if s['sblChgLots'] < 0], key=lambda x: x['sblChgLots'])[:10]
    sbl_short = sorted([s for s in all_stocks if s['sblChgLots'] > 0], key=lambda x: x['sblChgLots'], reverse=True)[:10]
    top20_rev = sorted([s for s in all_stocks if s['revYoy'] >= 30 and s['revYi'] >= 1.0 and (s['f5dYi'] + s['t5dYi']) > 0], key=lambda x: x['revYoy'], reverse=True)[:20]
    top20_valdef = sorted([s for s in all_stocks if s['dy'] >= 5.0 and 0 < s['pe'] <= 15.0 and (s['f5dYi'] + s['t5dYi']) >= 0], key=lambda x: x['dy'], reverse=True)[:20]

    # Multi-signal resonance (12 bullish signals)
    sig_sets = [
        ('🚀 創20日新高', {s['code'] for s in top20_breakout}),
        ('🤝 土洋合買', {s['code'] for s in top15_cobuy}),
        ('📈 法人連買≥3日', {s['code'] for s in top15_streak}),
        ('🧹 融資減+法人買', {s['code'] for s in wash_clean}),
        ('⚡ 營收爆發', {s['code'] for s in top20_rev}),
        ('🛡️ 高息低PE', {s['code'] for s in top20_valdef}),
        ('🎯 高券資比', {s['code'] for s in top15_short}),
        ('🔥 周轉前20', {s['code'] for s in top20}),
        ('📊 量增前20', {s['code'] for s in top20_volsurge}),
        ('🐋 千張大戶≥65%', {s['code'] for s in all_stocks if s['whalePct'] >= 65}),
        ('🐋 大戶週增吸籌', {s['code'] for s in top20_whale_accum}),
        ('🎯 投本比作帳', {s['code'] for s in top15_trustcap}),
    ]
    resonance_list = []
    for s in all_stocks:
        sigs = [lbl for lbl, cset in sig_sets if s['code'] in cset]
        s['resSignals'] = sigs
        s['resCount'] = len(sigs)
        if len(sigs) >= 2:
            resonance_list.append(s)
    resonance_list.sort(key=lambda x: (x['resCount'], x['f5dYi'] + x['t5dYi']), reverse=True)

    # 13. Rolling Resonance Tracker
    res_hist = {}
    if os.path.exists(RES_HIST_PATH):
        res_hist = json.load(open(RES_HIST_PATH, 'r', encoding='utf-8'))
    price_map = {s['code']: s for s in all_stocks}
    tracker_days = []
    for dt_k in sorted(res_hist.keys(), reverse=True):
        if dt_k == date_slash:
            continue
        entries = res_hist[dt_k]
        rets = []
        for e in entries:
            cur = price_map.get(e['code'])
            if cur and e.get('close', 0) > 0:
                r_pct = round((cur['close'] / e['close'] - 1.0) * 100.0, 2)
                rets.append({'code': e['code'], 'name': e['name'], 'retPct': r_pct, 'entryClose': e['close'], 'curClose': cur['close']})
        if rets:
            wins = sum(1 for x in rets if x['retPct'] > 0)
            best = max(rets, key=lambda x: x['retPct'])
            tracker_days.append({
                'entryDate': dt_k, 'count': len(rets),
                'winRate': round(wins / len(rets) * 100.0, 1),
                'avgRetPct': round(sum(x['retPct'] for x in rets) / len(rets), 2),
                'bestCode': best['code'], 'bestName': best['name'], 'bestRetPct': best['retPct'],
            })
    res_hist[date_slash] = [{'code': s['code'], 'name': s['name'], 'close': s['close'], 'resCount': s['resCount']} for s in resonance_list[:80]]
    res_hist = {k: res_hist[k] for k in sorted(res_hist.keys())[-5:]}
    with open(RES_HIST_PATH, 'w', encoding='utf-8') as f:
        json.dump(res_hist, f, ensure_ascii=False, indent=2)

    # 14. Flagship ETF Board
    etf_raw_map = {}
    for grp in (etf_nav.get('a1') or []):
        for item in grp.get('msgArray', []):
            etf_raw_map[str(item.get('a', '')).strip()] = item
    etf_list = []
    for code, name, cat in FLAGSHIP_ETFS:
        it = etf_raw_map.get(code, {})
        price = to_float(it.get('e'))
        nav = to_float(it.get('f'))
        prem = round(to_float(it.get('g')), 2)
        ins = inst_map.get(code, {'f1': 0, 't1': 0, 'd1': 0})
        etf_list.append({
            'code': code, 'name': name, 'cat': cat,
            'close': price, 'nav': nav, 'premPct': prem,
            'f1dLots': int(round(ins['f1'] / 1000.0)), 't1dLots': int(round(ins['t1'] / 1000.0)),
            'd1dLots': int(round(ins['d1'] / 1000.0)),
        })

    # 15. Build stocks_dict for UI (all ranked + core stocks)
    core_codes = {'2330', '2317', '2454', '2308', '2382', '6669', '2379', '3711', '2891', '2881', '2882', '2412'}
    for lst in (resonance_list[:80], top20, top20_volsurge, top20_breakout, top15_cobuy, top15_streak,
                top15_clash, top20_whale, top20_whale_accum, top20_whale_streak, top15_trustcap, top20_val, top15_short,
                wash_clean, wash_risk, sbl_cover, sbl_short, top20_rev, top20_valdef):
        for s in lst:
            core_codes.add(s['code'])

    stocks_dict = {}
    for s in all_stocks:
        if s['code'] not in core_codes:
            continue
        val_sc = min(5, max(1, round(3 + (1.2 if 0 < s['pe'] <= 15 else (-0.8 if s['pe'] > 35 else 0)) + (0.8 if s['pb'] and s['pb'] < 2 else 0))))
        tr_sc = min(5, max(1, round(3 + (1.2 if s['aboveMa20'] else -0.8) + (0.8 if s['is20dHigh'] else 0))))
        sw_sc = min(5, max(1, round(3 + (1.0 if s['chgPct'] >= 3 else (-1.0 if s['chgPct'] <= -3 else 0)) + (0.8 if s['volRatio'] >= 2 else 0))))
        ch_sc = min(5, max(1, round(3 + (1.0 if (s['f5dYi'] + s['t5dYi']) > 1 else (-1.0 if (s['f5dYi'] + s['t5dYi']) < -1 else 0)) + (0.8 if s['cStreak'] >= 3 else 0))))
        dy_sc = min(5, max(1, round(1 + min(4, s['dy'] / 1.8))))
        s['scores'] = {'value': val_sc, 'trend': tr_sc, 'swing': sw_sc, 'chip': ch_sc, 'dividend': dy_sc}
        s['aiSummary'] = {
            'trend': f'{date_slash} 收盤 {s["close"]} 元（{s["chgPct"]:+.2f}%），成交值 {s["valYi"]} 億元，月線乖離 {s["ma20Bias"]:+.2f}%。',
            'chip': f'{md_str} 外資 {s["f1dLots"]:+,d} 張（連買 {s["fStreak"]} 日）、投信 {s["t1dLots"]:+,d} 張（連買 {s["tStreak"]} 日）、融資 {s["mChg"]:+,d} 張。',
            'fundamental': f'PE {s["pe"] or "--"} 倍、殖利率 {s["dy"]}%、最新月營收 YoY {s["revYoy"]:+.1f}%。',
        }
        stocks_dict[s['code']] = s

    # 16. Sector Heatmap & Quadrant (with topStocks for UI detail table!)
    sec_agg = {}
    for s in all_stocks:
        a = sec_agg.setdefault(s['sector'], {'id': s['sector'], 'name': s['sector'], 'count': 0, 'chgSum': 0.0, 'foreign': 0.0, 'trust': 0.0, 'total': 0.0, 'members': []})
        a['count'] += 1
        a['chgSum'] += s['chgPct']
        a['foreign'] += s['f5dYi']
        a['trust'] += s['t5dYi']
        a['total'] += s['f5dYi'] + s['t5dYi']
        a['members'].append(s)
    sec_list = []
    for a in sec_agg.values():
        if a['count'] >= 3:
            desc = a['total'] >= 0
            top_m = sorted(a['members'], key=lambda x: x['f5dYi'] + x['t5dYi'], reverse=desc)[:6]
            sec_list.append({
                'id': a['id'], 'name': a['name'], 'count': a['count'],
                'avgChg': round(a['chgSum'] / a['count'], 2),
                'foreign': round(a['foreign'], 2), 'trust': round(a['trust'], 2), 'total': round(a['total'], 2),
                'topStocks': [{
                    'code': x['code'], 'name': x['name'], 'market': x['market'],
                    'foreign': round(x['f5dYi'], 2), 'trust': round(x['t5dYi'], 2),
                    'total': round(x['f5dYi'] + x['t5dYi'], 2),
                    'chgPct': round(x['chgPct'], 2), 'turnoverRate': round(x['turnoverPct'], 2),
                    'valYi': round(x['valYi'], 2), 'isNotice': x['isNotice'], 'isPunish': x['isPunish'],
                    'dayTradePct': round(x['dayTradePct'], 1),
                } for x in top_m],
            })
    sec_list.sort(key=lambda x: x['total'], reverse=True)
    buy_sectors = sec_list[:6]
    sell_sectors = sec_list[-6:][::-1]
    themes_ranked = sorted(sec_list, key=lambda x: x['avgChg'], reverse=True)[:16]

    # 17. Market Macro, BFI82U, Cross-Market & TAIFEX
    fmt_rows = (fmtqik or {}).get('data', [])
    last_fmt = fmt_rows[-1] if fmt_rows else None
    taiex_close = to_float(last_fmt[4]) if last_fmt else prev_data.get('taiexClose', 0)
    taiex_chg = to_float(last_fmt[5]) if last_fmt else 0.0
    taiex_chg_pct = round(taiex_chg / (taiex_close - taiex_chg) * 100.0, 2) if (taiex_close - taiex_chg) > 0 else 0.0
    today_val = round(to_float(last_fmt[2]) / 1e8, 1) if last_fmt else prev_data.get('todayValYi', 0)
    avg5_val = (sum(to_float(r[2]) / 1e8 for r in fmt_rows[-5:]) / len(fmt_rows[-5:])) if fmt_rows else today_val
    val_vs_avg5_pct = round((today_val / avg5_val - 1.0) * 100.0, 1) if avg5_val > 0 else 0.0

    # BFI82U
    f_yi, t_yi, d_prop_yi, d_hedge_yi = 0.0, 0.0, 0.0, 0.0
    for row in (bfi82u or {}).get('data', []):
        nm = str(row[0])
        net = round(to_float(row[3]) / 1e8, 2)
        if '外資及陸資' in nm:
            f_yi = net
        elif '投信' in nm:
            t_yi = net
        elif '自行買賣' in nm:
            d_prop_yi = net
        elif '避險' in nm:
            d_hedge_yi = net
    d_yi = round(d_prop_yi + d_hedge_yi, 2)
    tot_inst_yi = round(f_yi + t_yi + d_yi, 2)

    # Update 20-day flow series
    flow20 = prev_data.get('flow20d', {'dates': [], 'taiex': [], 'foreign': [], 'trust': [], 'dealer': []})
    if not flow20['dates'] or flow20['dates'][-1] != md_str:
        flow20['dates'] = (flow20['dates'] + [md_str])[-20:]
        flow20['taiex'] = (flow20['taiex'] + [taiex_close])[-20:]
        flow20['foreign'] = (flow20['foreign'] + [f_yi])[-20:]
        flow20['trust'] = (flow20['trust'] + [t_yi])[-20:]
        flow20['dealer'] = (flow20['dealer'] + [d_yi])[-20:]
    else:
        flow20['taiex'][-1], flow20['foreign'][-1], flow20['trust'][-1], flow20['dealer'][-1] = taiex_close, f_yi, t_yi, d_yi

    # Breadth from MI_INDEX table 7
    twse_up, twse_lu, twse_down, twse_ld, twse_flat = 500, 0, 500, 0, 50
    try:
        for row in mi_idx['tables'][7]['data']:
            m_nums = re.findall(r'[\d,]+', str(row[2]))
            if '上漲' in str(row[0]) and m_nums:
                twse_up = int(m_nums[0].replace(',', ''))
                twse_lu = int(m_nums[1].replace(',', '')) if len(m_nums) > 1 else 0
            elif '下跌' in str(row[0]) and m_nums:
                twse_down = int(m_nums[0].replace(',', ''))
                twse_ld = int(m_nums[1].replace(',', '')) if len(m_nums) > 1 else 0
            elif '持平' in str(row[0]) and m_nums:
                twse_flat = int(m_nums[0].replace(',', ''))
    except Exception:
        pass
    tot_up, tot_down = twse_up + tpex_up, twse_down + tpex_down
    up_ratio = round(tot_up / (tot_up + tot_down) * 100.0, 1) if (tot_up + tot_down) > 0 else 50.0

    # Cross-market live quotes (Yahoo Finance) with graceful fallback
    prev_gb = prev_data.get('globalBar', {})
    q_sox = fetch_yahoo_quote('^SOX')
    q_tsm = fetch_yahoo_quote('TSM')
    q_fx_cbc = fetch_taifex_openapi_fx()
    q_fx = q_fx_cbc or fetch_yahoo_quote('TWD=X')
    if q_fx:
        data_health['fx'] = 'ok'
    q_otc = fetch_tpex_index(target_ymd)

    sox_chg = round(q_sox['chgPct'], 2) if q_sox else prev_gb.get('soxChgPct', 0.0)
    tsm_adr_usd = round(q_tsm['close'], 2) if q_tsm else prev_gb.get('tsmAdrUsd', 358.0)
    tsm_adr_chg = round(q_tsm['chgPct'], 2) if q_tsm else prev_gb.get('tsmAdrChgPct', 0.0)
    usd_twd = round(q_fx['close'], 3) if q_fx else prev_gb.get('usdTwd', 33.12)
    fx_fen = round((q_fx['chg'] * 100), 1) if q_fx else 0.0
    fx_fen_str = f'{fx_fen:+.1f} 分 ({"貶" if fx_fen >= 0 else "升"})' if q_fx else prev_gb.get('usdTwdChgFen', '')

    tsm_close = price_map.get('2330', {}).get('close', 2145.0)
    tsm_adr_twd = round(tsm_adr_usd * usd_twd / 5.0, 1)
    tsm_adr_prem = round((tsm_adr_twd / tsm_close - 1.0) * 100.0, 2) if tsm_close > 0 else 0.0

    # TAIFEX Futures & Options (with graceful fallback to prev_data)
    prev_sent = prev_data.get('sentiment', {})
    taifex_fut = fetch_taifex_futures_oi(date_slash)
    taifex_pc = fetch_taifex_pc_ratio()
    if taifex_fut or taifex_pc:
        data_health['taifex'] = 'ok'

    f_oi = taifex_fut['foreign'] if taifex_fut else prev_sent.get('foreignFuturesOi', -105166)
    f_oi_chg = (f_oi - prev_sent.get('foreignFuturesOi', f_oi)) if taifex_fut else 0
    t_oi = taifex_fut.get('trust', prev_sent.get('trustFuturesOi', 100254)) if taifex_fut else prev_sent.get('trustFuturesOi', 100254)
    t_oi_chg = (t_oi - prev_sent.get('trustFuturesOi', t_oi)) if taifex_fut else 0
    d_oi = taifex_fut.get('dealer', -3277) if taifex_fut else -3277
    pcr = taifex_pc['pcRatio'] if taifex_pc else prev_sent.get('pcRatio', 61.35)
    pcr_chg = round(pcr - prev_sent.get('pcRatio', pcr), 2) if taifex_pc else 0.0

    vix = prev_sent.get('vix', 37.42)
    ret_mtx = prev_sent.get('retailMtxPct', 24.57)
    ret_tmf = prev_sent.get('retailTmfPct', 33.08)
    mm_est = round(prev_sent.get('marginMaintEst', 158.6) * (1 + taiex_chg_pct / 100.0 * 0.7), 2)
    fut_yi = round(f_oi_chg * taiex_close * 200.0 / 1e8, 2) if taifex_fut else 0.0
    opt_yi = prev_sent.get('foreignTri', {}).get('optionsYi', 10.10)
    ftri = round(f_yi + fut_yi + opt_yi, 2)

    otc_close = round(q_otc['close'], 2) if q_otc else prev_sent.get('structure', {}).get('otcClose', 304.01)
    otc_chg = round(q_otc['chg'], 2) if q_otc else 0.0
    otc_chg_pct = round(q_otc['chgPct'], 2) if q_otc else 0.0

    # 18. Macro Regime Score (8-factor transparent model)
    score = 50
    factors = []
    d1 = 12 if ftri >= 150 else (6 if ftri >= 50 else (-12 if ftri <= -150 else (-6 if ftri <= -50 else 0)))
    score += d1
    factors.append({'name': '外資期現選三合一', 'val': f'{ftri:+.2f} 億', 'delta': d1, 'note': '外資現貨＋期貨＋選擇權淨心態'})
    d2 = 10 if f_oi >= 0 else (4 if f_oi >= -25000 else (-10 if f_oi <= -60000 else (-6 if f_oi <= -40000 else -2)))
    score += d2
    factors.append({'name': '外資台指期未平倉', 'val': f'{f_oi:,d} 口', 'delta': d2, 'note': '期貨空單避險壓力評估'})
    avg_ret = (ret_mtx + ret_tmf) / 2.0
    d3 = 10 if avg_ret <= -15 else (5 if avg_ret <= -5 else (-10 if avg_ret >= 20 else (-5 if avg_ret >= 10 else 0)))
    score += d3
    factors.append({'name': '散戶小台/微台反指標', 'val': f'{ret_mtx:+.1f}% / {ret_tmf:+.1f}%', 'delta': d3, 'note': '散戶偏多為短線反指標'})
    d4 = 8 if pcr >= 120 else (4 if pcr >= 100 else (-8 if pcr <= 75 else (-4 if pcr <= 90 else 0)))
    score += d4
    factors.append({'name': '選擇權 P/C Ratio', 'val': f'{pcr:.2f}%', 'delta': d4, 'note': '低於 75% 偏空警戒、高於 100% 偏多'})
    d5 = 6 if vix <= 16 else (2 if vix <= 22 else (-8 if vix >= 30 else (-4 if vix >= 25 else 0)))
    score += d5
    factors.append({'name': '台指 VIX 恐慌度', 'val': f'{vix:.2f}', 'delta': d5, 'note': '高檔波動風險指標'})
    d6 = 8 if ma20_above_pct >= 60 else (4 if ma20_above_pct >= 50 else (-6 if (ma20_above_pct < 45 and otc_chg_pct < -0.8) else (-3 if ma20_above_pct < 45 else 0)))
    score += d6
    factors.append({'name': '月線寬度／拉積結構', 'val': f'{ma20_above_pct}% / 櫃{otc_chg_pct:+.2f}%', 'delta': d6, 'note': '上市普通股站上 20 日線比例'})
    d7 = (4 if mm_est >= 165 else (2 if mm_est >= 155 else (-8 if mm_est < 140 else (-4 if mm_est < 150 else 0)))) + (5 if market_sbl_chg_lots <= -30000 else (-5 if market_sbl_chg_lots >= 30000 else 0))
    score += d7
    factors.append({'name': '融資維持率／借券回補', 'val': f'{mm_est:.1f}% / {market_sbl_chg_lots:+,d}張', 'delta': d7, 'note': '維持率安全空間與借券空單變化'})
    d8 = 10 if (sox_chg >= 2 and tsm_adr_chg >= 2) else (5 if sox_chg >= 0.5 else (-10 if sox_chg <= -2 else (-5 if sox_chg <= -0.5 else 0)))
    score += d8
    factors.append({'name': '美股費半／TSM ADR', 'val': f'{sox_chg:+.2f}% / {tsm_adr_chg:+.2f}%', 'delta': d8, 'note': '跨市場半導體動能連動'})
    score = max(0, min(100, score))

    if score >= 80:
        tier, alloc, tone, guide = '強勢多頭進攻區', '80% – 100%', 'rose', '籌碼與趨勢全面共振，可積極順勢操作領漲主流股。'
    elif score >= 60:
        tier, alloc, tone, guide = '偏多震盪操作區', '60% – 75%', 'amber', '多方佔優但留意輪動節奏，聚焦多訊號共振與法人連買標的。'
    elif score >= 40:
        tier, alloc, tone, guide = '中性區間選股區', '40% – 55%', 'sky', '指數震盪分歧，建議控管部位並嚴守 20 日均線進出紀律。'
    elif score >= 20:
        tier, alloc, tone, guide = '高警戒防守區', '20% – 35%', 'emerald', '期權避險或波動風險偏高，建議降槓桿、避開高檔當沖過熱股。'
    else:
        tier, alloc, tone, guide = '系統性風險避險區', '0% – 20%', 'slate', '極端空頭或恐慌洗盤階段，現金為王、靜待籌碼落底。'
    macro_regime = {'score': score, 'tier': tier, 'alloc': alloc, 'tone': tone, 'guide': guide, 'factors': factors}

    # 19. Punish Countdown Calendar
    punish_calendar = []
    for row in twse_punish.get('data', []):
        code = str(row[2]).strip() if len(row) > 2 else ''
        if not re.match(r'^\d{4}$', code) or code.startswith('00'):
            continue
        parts = re.split(r'[～~-]', str(row[6]).strip()) if len(row) > 6 else []
        if len(parts) != 2:
            continue
        sd, ed = parse_roc_date(parts[0]), parse_roc_date(parts[1])
        if not sd or not ed or ed < ref_dt:
            continue
        m = re.search(r'每([二五二十\d]+)分鐘', str(row[8]) if len(row) > 8 else '')
        iv = m.group(1).replace('二十', '20').replace('五', '5').replace('二', '2') if m else ''
        st_i = price_map.get(code, {})
        punish_calendar.append({
            'code': code, 'name': str(row[3]).strip(), 'market': '上市',
            'start': sd.strftime('%m/%d'), 'end': ed.strftime('%m/%d'),
            'release': next_tday(ed).strftime('%m/%d'), 'remDays': tdays_after(ref_dt, ed),
            'interval': f'每 {iv} 分盤' if iv else '分盤撮合',
            'status': '即將進處置' if sd > ref_dt else '處置中',
            'close': st_i.get('close', 0), 'chgPct': st_i.get('chgPct', 0), 'inDict': code in stocks_dict,
        })
    for row in tpex_punish:
        code = str(row.get('SecuritiesCompanyCode', '')).strip()
        if not re.match(r'^\d{4}$', code) or code.startswith('00'):
            continue
        parts = re.split(r'[～~-]', str(row.get('DispositionPeriod', '')).strip())
        if len(parts) != 2:
            continue
        sd, ed = parse_roc_date(parts[0]), parse_roc_date(parts[1])
        if not sd or not ed or ed < ref_dt:
            continue
        m = re.search(r'每([二五二十\d]+)分鐘', str(row.get('DisposalCondition', '')))
        iv = m.group(1).replace('二十', '20').replace('五', '5').replace('二', '2') if m else ''
        st_i = price_map.get(code, {})
        punish_calendar.append({
            'code': code, 'name': str(row.get('CompanyName', '')).strip(), 'market': '上櫃',
            'start': sd.strftime('%m/%d'), 'end': ed.strftime('%m/%d'),
            'release': next_tday(ed).strftime('%m/%d'), 'remDays': tdays_after(ref_dt, ed),
            'interval': f'每 {iv} 分盤' if iv else '分盤撮合',
            'status': '即將進處置' if sd > ref_dt else '處置中',
            'close': st_i.get('close', 0), 'chgPct': st_i.get('chgPct', 0), 'inDict': code in stocks_dict,
        })
    punish_calendar.sort(key=lambda x: (x['remDays'], x['code']))

    # Compute dynamic ex-TSM index estimate & rolling upcoming 5-trading-day events
    tsm_chg_ntd = price_map.get('2330', {}).get('chg', 0.0)
    ex_tsm_chg = round(taiex_chg - tsm_chg_ntd * 8.1, 2)
    prev_ex_cl = prev_sent.get('structure', {}).get('exTsmClose', 21000.0) or 21000.0
    ex_tsm_close = round(prev_ex_cl + ex_tsm_chg, 2)
    ex_tsm_chg_pct = round(ex_tsm_chg / prev_ex_cl * 100.0, 2) if prev_ex_cl > 0 else 0.0

    wd_names = ['一', '二', '三', '四', '五', '六', '日']
    upcoming_events = []
    cur_ev = ref_dt + dt.timedelta(days=1)
    for _ in range(10):
        if len(upcoming_events) >= 5:
            break
        d_lbl = f'{cur_ev.strftime("%m/%d")} ({wd_names[cur_ev.weekday()]})'
        if cur_ev in TW_HOLIDAYS:
            upcoming_events.append({'date': d_lbl, 'tag': '國定休市', 'tone': 'sky', 'title': '台灣股市休市日', 'desc': '證交所與櫃買中心休市，留意歐美股市與 ADR 連動變化。'})
        elif cur_ev.weekday() < 5:
            rel_hits = [p['name'] for p in punish_calendar if p.get('release') == cur_ev.strftime('%m/%d')]
            if cur_ev.weekday() == 2:
                is_monthly = (15 <= cur_ev.day <= 21)
                upcoming_events.append({
                    'date': d_lbl, 'tag': '月選結算' if is_monthly else '週選結算', 'tone': 'amber',
                    'title': '台指期貨與月選擇權結算日' if is_monthly else '台指週選擇權結算日',
                    'desc': '留意結算日 13:00–13:30 尾盤權值股波動與外資未平倉轉倉動向。'
                })
            elif rel_hits:
                upcoming_events.append({
                    'date': d_lbl, 'tag': '處置出關', 'tone': 'purple',
                    'title': f'處置股解禁日（{"、".join(rel_hits[:3])}{"等" if len(rel_hits) > 3 else ""}）',
                    'desc': f'共 {len(rel_hits)} 檔個股結束分盤交易恢復正常撮合，留意流動性釋放與籌碼換手。'
                })
            elif (cur_ev + dt.timedelta(days=1)).month != cur_ev.month:
                upcoming_events.append({
                    'date': d_lbl, 'tag': '月底作帳', 'tone': 'rose',
                    'title': '月底收月線＆投信集團作帳日',
                    'desc': '留意投信高投本比個股尾盤作帳與結帳調節波動。'
                })
        cur_ev += dt.timedelta(days=1)
    if not upcoming_events:
        upcoming_events = prev_data.get('upcomingEvents', [])

    # 20. Assemble & Save data.json
    new_data = {
        'date': date_slash,
        'updatedAt': updated_at,
        'dataHealth': {
            **data_health,
            'twseCount': sum(1 for s in all_stocks if s['market'] == '上市'),
            'tpexCount': sum(1 for s in all_stocks if s['market'] == '上櫃'),
        },
        'taiexClose': taiex_close,
        'taiexChg': taiex_chg,
        'taiexChgPct': taiex_chg_pct,
        'todayValYi': today_val,
        'valVsAvg5Pct': val_vs_avg5_pct,
        'globalBar': {
            'soxChgPct': sox_chg, 'tsmAdrUsd': tsm_adr_usd, 'tsmAdrChgPct': tsm_adr_chg,
            'tsmAdrTwd': tsm_adr_twd, 'tsmAdrPremium': tsm_adr_prem,
            'usdTwd': usd_twd, 'usdTwdChgFen': fx_fen_str,
        },
        'kpis': [
            {'label': '外資（上市）', 'val': f'{f_yi:+.2f} 億', 'tone': 'up' if f_yi >= 0 else 'down', 'sub': f'BFI82U 單日實測・台指期淨額 {f_oi:,d} 口'},
            {'label': '投信（上市）', 'val': f'{t_yi:+.2f} 億', 'tone': 'up' if t_yi >= 0 else 'down', 'sub': f'台指期淨多單 {t_oi:+,d} 口'},
            {'label': '自營商（上市）', 'val': f'{d_yi:+.2f} 億', 'tone': 'up' if d_yi >= 0 else 'down', 'sub': f'自行 {d_prop_yi:+.2f} 億・避險 {d_hedge_yi:+.2f} 億（三大法人合計 {tot_inst_yi:+.2f} 億）'},
            {'label': '融資（上市）', 'val': f'{twse_margin_diff_yi:+.2f} 億', 'tone': 'up' if twse_margin_diff_yi >= 0 else 'down', 'sub': f'餘額 {twse_margin_bal_yi:,.1f} 億（融券 {twse_short_diff:+,d} 張至 {twse_short_bal_wan} 萬張）'},
            {'label': '月線多頭寬度', 'val': f'{ma20_above_pct}%', 'tone': 'up' if ma20_above_pct >= 50 else 'down', 'sub': f'上市普通股 {above_ma20_cnt}/{total_ma20_cnt} 檔站上 20 日均線'},
            {'label': '成交值（上市）', 'val': f'{today_val:,.1f} 億', 'tone': 'up' if taiex_chg >= 0 else 'down', 'sub': f'當沖金額比 {dt_pct_val}%・上櫃成交 {round(tpex_val_ntd/1e8, 1):,.1f} 億'},
        ],
        'sentiment': {
            'foreignFuturesOi': f_oi, 'foreignFuturesChg': f_oi_chg,
            'trustFuturesOi': t_oi, 'trustFuturesChg': t_oi_chg,
            'instFuturesNet': f_oi + t_oi + d_oi,
            'pcRatio': pcr, 'pcRatioChg': pcr_chg,
            'vix': vix, 'vixChg': 0.0,
            'optRange': prev_sent.get('optRange', '38,000 – 42,900'),
            'marginMaintEst': mm_est, 'marginMaintPrev': prev_sent.get('marginMaintEst', mm_est),
            'marginMaintOfficial': mm_est, 'marginCallLine': 120.0,
            'marginStruct': margin_struct,
            'sblBalWan': market_sbl_bal_wan, 'sblChgLots': market_sbl_chg_lots,
            'noticeCount': len(notice_map), 'punishCount': len(punish_map),
            'ma20AboveCnt': above_ma20_cnt, 'ma20TotalCnt': total_ma20_cnt, 'ma20AbovePct': ma20_above_pct,
            'retailMtxPct': ret_mtx, 'retailMtxPrev': prev_sent.get('retailMtxPct', ret_mtx),
            'retailTmfPct': ret_tmf, 'retailTmfPrev': prev_sent.get('retailTmfPct', ret_tmf),
            'foreignTri': {'spotYi': f_yi, 'futuresYi': fut_yi, 'optionsYi': opt_yi, 'totalYi': ftri},
            'structure': {
                'exTsmClose': ex_tsm_close,
                'exTsmChg': ex_tsm_chg,
                'exTsmChgPct': ex_tsm_chg_pct,
                'otcClose': otc_close, 'otcChg': otc_chg, 'otcChgPct': otc_chg_pct,
                'otcValYi': round(tpex_val_ntd / 1e8, 1),
                'govBankYi': prev_sent.get('structure', {}).get('govBankYi', 0),
                'govBankTopBuy': prev_sent.get('structure', {}).get('govBankTopBuy', '--'),
                'govBankTopSell': prev_sent.get('structure', {}).get('govBankTopSell', '--'),
            },
            'dealerWall': prev_sent.get('dealerWall', {}),
            'macroRegime': macro_regime,
            'tdccDate': tdcc_date, 'tdccPrevDate': tdcc_prev_date,
            'breadth': {
                'totUp': tot_up, 'totDown': tot_down, 'totFlat': twse_flat + tpex_flat,
                'totLu': twse_lu + tpex_lu, 'totLd': twse_ld + tpex_ld, 'upRatio': up_ratio,
                'twseUp': twse_up, 'twseLu': twse_lu, 'twseDown': twse_down, 'twseLd': twse_ld,
                'tpexUp': tpex_up, 'tpexLu': tpex_lu, 'tpexDown': tpex_down, 'tpexLd': tpex_ld,
            },
        },
        'summaryBullets': [
            f'{md_str} 加權指數收 {taiex_close:,.2f} 點（{taiex_chg:+.2f} 點 / {taiex_chg_pct:+.2f}%），上市成交值 {today_val:,.1f} 億元；櫃買指數收 {otc_close:,.2f} 點（{otc_chg_pct:+.2f}%），上市普通股站上 20 日線比例為 {ma20_above_pct}%。',
            f'三大法人（證交所 BFI82U）：外資 {f_yi:+.2f} 億、投信 {t_yi:+.2f} 億、自營商 {d_yi:+.2f} 億，合計 {tot_inst_yi:+.2f} 億元；外資台指期未平倉 {f_oi:,d} 口（{f_oi_chg:+,d} 口）。',
            f'資券與借券：上市融資 {twse_margin_diff_yi:+.2f} 億至 {twse_margin_bal_yi:,.1f} 億，融券 {twse_short_diff:+,d} 張至 {twse_short_bal_wan} 萬張；借券賣出餘額單日變動 {market_sbl_chg_lots:+,d} 張至 {market_sbl_bal_wan} 萬張。',
            f'跨市場與風控：前夜費半 {sox_chg:+.2f}%、TSM ADR 收 ${tsm_adr_usd:.2f}（{tsm_adr_chg:+.2f}%，折溢價 {tsm_adr_prem:+.2f}%）、USD/TWD {usd_twd:.3f}；大盤多空溫度總分 {score}/100（{tier}，建議持股 {alloc}）。',
        ],
        'flow20d': flow20,
        'chip5dDates': chip5d_dates_asc,
        'price20dDates': price20d_dates,
        'resonanceCodes': [s['code'] for s in resonance_list[:80]],
        'resonanceTracker': tracker_days,
        'top20Codes': [s['code'] for s in top20],
        'volSurgeCodes': [s['code'] for s in top20_volsurge],
        'breakoutCodes': [s['code'] for s in top20_breakout],
        'revGrowthCodes': [s['code'] for s in top20_rev],
        'valueDefCodes': [s['code'] for s in top20_valdef],
        'etfList': etf_list,
        'coBuyCodes': [s['code'] for s in top15_cobuy],
        'streakCodes': [s['code'] for s in top15_streak],
        'clashCodes': [s['code'] for s in top15_clash],
        'whaleCodes': [s['code'] for s in top20_whale],
        'whaleAccumCodes': [s['code'] for s in top20_whale_accum],
        'whaleStreakCodes': [s['code'] for s in top20_whale_streak],
        'trustCapCodes': [s['code'] for s in top15_trustcap],
        'topValCodes': [s['code'] for s in top20_val],
        'shortCodes': [s['code'] for s in top15_short],
        'washCleanCodes': [s['code'] for s in wash_clean],
        'washRiskCodes': [s['code'] for s in wash_risk],
        'sblCoverCodes': [s['code'] for s in sbl_cover],
        'sblShortCodes': [s['code'] for s in sbl_short],
        'buySectors': buy_sectors,
        'sellSectors': sell_sectors,
        'themesRanked': themes_ranked,
        'allSectorsQuad': [a for a in sec_list if a['count'] >= 5],
        'punishCalendar': punish_calendar,
        'upcomingEvents': upcoming_events,
        'stocks': stocks_dict,
    }

    with open(DATA_JSON, 'w', encoding='utf-8') as f:
        json.dump(new_data, f, ensure_ascii=False)
    print(f'[OK] Updated data.json ({date_slash} {updated_at}), {len(stocks_dict)} stocks, Macro={score}/100.')


if __name__ == '__main__':
    main()
