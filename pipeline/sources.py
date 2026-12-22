"""Data fetchers for FMD. Every fetcher returns None (or an empty result) on failure
and records the result in STATUS, so one bad source never stops the build."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET_XML
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

STATUS: dict[str, dict] = {}
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"})
_lock = threading.Lock()
BREAKER: dict[str, int] = {}        # consecutive hard failures per source
MAX_CONSEC = {"yahoo": 6, "cboe": 6, "fred": 2, "cboe_options": 4, "pdg_proxy": 12, "nasdaq_hist": 8}
DEADLINE = {"t": None}               # set by build.py; no new requests after this time
RELAY = {"url": "", "key": "", "ok": False}   # FMD Cloudflare relay (worker/fmd-relay.js)
RELAY_FIRST = {"yahoo", "cboe", "cboe_options", "fred", "yahoo_rss", "bls", "nasdaq"}  # sites that refuse GitHub's servers


def relay_check():
    if not RELAY["url"]:
        return {"configured": False}
    try:
        r = S.get(RELAY["url"].rstrip("/") + "/health", timeout=(5, 10))
        RELAY["ok"] = r.status_code == 200 and '"ok":true' in r.text.replace(" ", "")
        out = {"configured": True, "ok": RELAY["ok"], "code": r.status_code}
        try:
            out["timer"] = bool(r.json().get("timer"))
        except ValueError:
            pass
        return out
    except requests.RequestException as e:
        RELAY["ok"] = False
        return {"configured": True, "ok": False, "error": type(e).__name__}


def note(src: str, ok: bool, err: str | None = None, secs: float = 0.0):
    with _lock:
        s = STATUS.setdefault(src, {"ok": 0, "fail": 0, "secs": 0.0})
        s["secs"] = round(s.get("secs", 0) + secs, 1)
        if ok:
            s["ok"] += 1
        else:
            s["fail"] += 1
            if err:
                s["last_error"] = err[:160]


def time_left():
    return (DEADLINE["t"] - time.time()) if DEADLINE["t"] else 1e9


def log(msg: str):
    """Progress line with elapsed time (goes to build.log on the data branch)."""
    el = time.time() - LOG_T0[0]
    print(f"[{el:6.1f}s] {msg}", flush=True)


LOG_T0 = [time.time()]


def get(url, src, *, params=None, headers=None, timeout=(6, 20), tries=2, pause=1.0, max_secs=None):
    """GET with retries. A source that fails hard many times in a row is skipped for the rest of the run."""
    if time_left() <= 0:
        note(src, False, "skipped: run time limit")
        return None
    if BREAKER.get(src, 0) >= MAX_CONSEC.get(src, 6):
        note(src, False, "skipped: source not answering")
        return None
    err, hard = None, False
    t0 = time.time()
    cap = max_secs or (150 if "/options/" in url else 15 if src == "fred" else 40)
    if RELAY["ok"] and src in RELAY_FIRST:
        full = requests.Request("GET", url, params=params).prepare().url
        params = {"url": full}
        if RELAY["key"]:
            params["key"] = RELAY["key"]
        url, headers = RELAY["url"].rstrip("/") + "/", None
    for i in range(tries):
        try:
            r = S.get(url, params=params, headers=headers, timeout=timeout, stream=True)
            if r.status_code == 200:
                # read with a wall-clock cap: a slow server cannot hold the run
                buf, t1 = bytearray(), time.time()
                for chunk in r.iter_content(1 << 16):
                    buf.extend(chunk)
                    if time.time() - t1 > cap:
                        r.close()
                        raise requests.exceptions.ReadTimeout(f"download over {cap}s")
                r._content = bytes(buf)
                r._content_consumed = True
            if r.status_code == 200 and r.content:
                with _lock:
                    BREAKER[src] = 0
                note(src, True, secs=time.time() - t0)
                return r
            err = f"HTTP {r.status_code}"
            hard = r.status_code in (401, 403, 429) or r.status_code >= 500
            if r.status_code in (400, 401, 403, 404, 410):
                break
        except requests.RequestException as e:
            err, hard = type(e).__name__, True
        if i < tries - 1:
            time.sleep(pause * (i + 1))
    if hard:
        with _lock:
            BREAKER[src] = BREAKER.get(src, 0) + 1
    note(src, False, f"{err} {url[:90]}", secs=time.time() - t0)
    return None


def fnum(v):
    try:
        if v is None or v == "" or v == ".":
            return None
        x = float(str(v).replace(",", "").replace("$", "").replace("%", ""))
        return x if x == x else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ Yahoo
_yh = {"strikes": 0, "last": 0.0}
YAHOO_MAX_STRIKES = 8


def _yh_wait(gap=0.25):
    with _lock:
        now = time.time()
        nxt = max(now, _yh["last"] + gap)
        _yh["last"] = nxt
    if nxt > now:
        time.sleep(nxt - now)


def yahoo_chart(sym: str, range_: str = "2y", interval: str = "1d", prepost: bool = False):
    """Raw Yahoo chart result (dict) or None."""
    params = {"range": range_, "interval": interval, "includePrePost": "true" if prepost else "false"}
    for host in ("query1", "query2"):
        _yh_wait()
        r = get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{quote(sym)}", "yahoo",
                params=params, tries=1, timeout=(5, 12))
        if r is None:
            continue
        try:
            return r.json()["chart"]["result"][0]
        except (ValueError, KeyError, IndexError, TypeError):
            note("yahoo", False, f"bad json {sym}")
    return None


def yahoo_daily(sym: str, range_: str = "2y"):
    """[(iso_date, close)] from Yahoo daily bars, plus meta."""
    res = yahoo_chart(sym, range_, "1d")
    if not res:
        return None, None
    ts = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    closes = q.get("close") or []
    tz = ZoneInfo(res.get("meta", {}).get("exchangeTimezoneName") or "America/New_York")
    out = []
    for t, c in zip(ts, closes):
        if c is None:
            continue
        out.append((datetime.fromtimestamp(t, tz).date().isoformat(), round(float(c), 6)))
    return out, res.get("meta", {})


def yahoo_intraday(sym: str, prepost: bool = True):
    """Latest price, previous close, time and an intraday sparkline."""
    res = yahoo_chart(sym, "1d", "5m", prepost=prepost)
    if not res:
        return None
    meta = res.get("meta", {})
    ts = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    pts = [(t, c) for t, c in zip(ts, q.get("close") or []) if c is not None]
    price = fnum(meta.get("regularMarketPrice"))
    prev = fnum(meta.get("chartPreviousClose")) or fnum(meta.get("previousClose"))
    t = meta.get("regularMarketTime")
    if pts and prepost:
        # with pre/post bars the last bar can be newer than regularMarketPrice
        if not t or pts[-1][0] > t:
            price, t = float(pts[-1][1]), pts[-1][0]
    if price is None:
        return None
    step = max(1, len(pts) // 78)
    spark = [round(float(c), 6) for _, c in pts[::step]]
    return {"price": price, "prev": prev, "time": t, "spark": spark, "src": "yahoo"}


# ------------------------------------------------------------------ PDG Cloudflare Worker (Yahoo via Cloudflare)
PROXY = {"url": ""}


def _raw(v):
    if isinstance(v, dict):
        return fnum(v.get("raw"))
    return fnum(v)


def pdg_quote(sym: str):
    """Yahoo quote summary through the PDG worker: price, previous close, 50/200-day averages, 52-week range,
    plus monthly closes from its chart."""
    base = PROXY["url"].rstrip("/")
    if not base:
        return None
    _yh_wait(0.6)
    r = get(f"{base}/", "pdg_proxy", params={"symbol": sym}, tries=2, timeout=(6, 30))
    if not r:
        return None
    try:
        d = r.json()
    except ValueError:
        note("pdg_proxy", False, f"bad json {sym}")
        return None
    res = (((d.get("quote") or {}).get("quoteSummary") or {}).get("result") or [None])[0] or {}
    pr, sd = res.get("price") or {}, res.get("summaryDetail") or {}
    price = _raw(pr.get("regularMarketPrice"))
    if price is None:
        note("pdg_proxy", False, f"no price {sym}")
        return None
    prev = _raw(pr.get("regularMarketPreviousClose")) or _raw(sd.get("previousClose"))
    t = _raw(pr.get("regularMarketTime"))
    state = pr.get("marketState") or ""
    # outside the regular session, use the pre/post price when Yahoo has one
    for k, st in (("preMarketPrice", "PRE"), ("postMarketPrice", "POST")):
        v = _raw(pr.get(k))
        if v and state.startswith(st):
            price = v
            t = _raw(pr.get(k.replace("Price", "Time"))) or t
    q = {"price": price, "prev": prev, "time": int(t) if t else None, "spark": [], "src": "yahoo via PDG worker",
         "ma50": _raw(sd.get("fiftyDayAverage")), "ma200": _raw(sd.get("twoHundredDayAverage")),
         "hi52": _raw(sd.get("fiftyTwoWeekHigh")), "lo52": _raw(sd.get("fiftyTwoWeekLow"))}
    ch = (((d.get("dividends") or {}).get("chart") or {}).get("result") or [None])[0] or {}
    ts = ch.get("timestamp") or []
    cl = (((ch.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
    q["monthly"] = [(datetime.fromtimestamp(a, ET).date().isoformat(), float(b)) for a, b in zip(ts, cl) if b is not None][-30:]
    return q


# ------------------------------------------------------------------ Nasdaq (quotes and daily history)
NASDAQ_HDR = {"Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com",
              "Referer": "https://www.nasdaq.com/"}


def nasdaq_hist(sym: str, assetclass: str, days: int = 760):
    frm = (date.today() - timedelta(days=days)).isoformat()
    r = get(f"https://api.nasdaq.com/api/quote/{quote(sym)}/historical", "nasdaq_hist",
            params={"assetclass": assetclass, "fromdate": frm, "todate": date.today().isoformat(), "limit": 9999},
            headers=NASDAQ_HDR, tries=2, timeout=(6, 25))
    if not r:
        return None
    try:
        rows = ((((r.json().get("data") or {}).get("tradesTable")) or {}).get("rows")) or []
    except (ValueError, AttributeError):
        return None
    out = []
    for x in rows:
        try:
            d = datetime.strptime(x.get("date", ""), "%m/%d/%Y").date().isoformat()
        except ValueError:
            continue
        c = fnum(x.get("close"))
        if c is not None:
            out.append((d, c))
    out.sort()
    return out or None


# ------------------------------------------------------------------ probes (which routes work from this runner)
def probes():
    tests = {
        "cboe_quote_hdr": (f"https://cdn.cboe.com/api/global/delayed_quotes/quotes/_SPX.json",
                           {"Origin": "https://www.cboe.com", "Referer": "https://www.cboe.com/"}),
        "cboe_options_hdr": (f"https://cdn.cboe.com/api/global/delayed_quotes/options/_VIX.json",
                             {"Origin": "https://www.cboe.com", "Referer": "https://www.cboe.com/"}),
        "fred_api_nokey": ("https://api.stlouisfed.org/fred/series/observations?series_id=DGS10&file_type=json", {}),
        "fred_txt": ("https://fred.stlouisfed.org/data/DGS10.txt", {}),
        "stooq": ("https://stooq.com/q/d/l/?s=%5Espx&i=d", {}),
        "yahoo_spark": ("https://query2.finance.yahoo.com/v7/finance/spark?symbols=%5EGSPC&range=5d&interval=1d", {}),
        "nasdaq_spx": ("https://api.nasdaq.com/api/quote/SPX/info?assetclass=index", NASDAQ_HDR),
        "nasdaq_hist_spy": ("https://api.nasdaq.com/api/quote/SPY/historical?assetclass=etf&fromdate=2026-11-01&limit=50", NASDAQ_HDR),
        "nasdaq_options": ("https://api.nasdaq.com/api/quote/AAPL/option-chain?assetclass=stocks&limit=5", NASDAQ_HDR),
        "cnbc_quote": ("https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?symbols=.SPX&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json", {}),
    }
    if PROXY["url"]:
        tests["pdg_proxy"] = (PROXY["url"].rstrip("/") + "/?symbol=%5EGSPC", {})
    if RELAY["ok"]:
        k = f"&key={RELAY['key']}" if RELAY["key"] else ""
        base = RELAY["url"].rstrip("/")
        tests["relay_probe"] = (f"{base}/probe?x=1{k}", {})
        tests["relay_fred_csv"] = (f"{base}/?url=" + quote("https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10&cosd=2026-11-01", safe="") + k, {})
        tests["relay_fred_txt"] = (f"{base}/?url=" + quote("https://fred.stlouisfed.org/data/DGS10.txt", safe="") + k, {})
    out = {}
    for k, (u, h) in tests.items():
        t0 = time.time()
        try:
            r = S.get(u, headers=h or None, timeout=(5, 25 if k.startswith("relay") else 12))
            out[k] = {"code": r.status_code, "bytes": len(r.content), "secs": round(time.time() - t0, 1),
                      "head": r.text[:300 if k == "relay_probe" else 120].replace("\n", " ")}
        except requests.RequestException as e:
            out[k] = {"error": type(e).__name__, "secs": round(time.time() - t0, 1)}
    return out


# ------------------------------------------------------------------ Cboe (delayed 15 min)
CBOE = "https://cdn.cboe.com/api/global/delayed_quotes"
CBOE_HDR = {"Origin": "https://www.cboe.com", "Referer": "https://www.cboe.com/"}


def cboe_quote(sym: str):
    r = get(f"{CBOE}/quotes/{sym}.json", "cboe", tries=2, headers=CBOE_HDR)
    if not r:
        return None
    try:
        d = r.json().get("data") or {}
    except ValueError:
        note("cboe", False, f"bad json {sym}")
        return None
    price = fnum(d.get("current_price")) or fnum(d.get("close"))
    prev = fnum(d.get("prev_day_close"))
    if price is None:
        return None
    t = d.get("last_trade_time")
    ts = None
    if t:
        try:
            ts = int(datetime.fromisoformat(t.replace("Z", "")).replace(tzinfo=ET).timestamp())
        except ValueError:
            ts = None
    return {"price": price, "prev": prev, "time": ts, "spark": [], "src": "cboe",
            "iv30": fnum(d.get("iv30"))}


def cboe_daily(sym: str):
    r = get(f"{CBOE}/charts/historical/{sym}.json", "cboe", tries=2, timeout=(6, 25), headers=CBOE_HDR)
    if not r:
        return None
    try:
        rows = r.json().get("data") or []
    except ValueError:
        return None
    out = []
    for row in rows:
        c = fnum(row.get("close"))
        d = (row.get("date") or "")[:10]
        if c is not None and d:
            out.append((d, c))
    out.sort()
    return out[-520:] or None


def cboe_options(sym: str = "_SPX"):
    r = get(f"{CBOE}/options/{sym}.json", "cboe_options", tries=2, timeout=(8, 90), headers=CBOE_HDR)
    if not r:
        return None
    try:
        return r.json()
    except ValueError:
        note("cboe_options", False, "bad json")
        return None


# ------------------------------------------------------------------ FRED (no key)
def fred_series(sid: str, start: str = "2015-01-01"):
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:   # official API (reachable from GitHub); free key from fred.stlouisfed.org
        r = get("https://api.stlouisfed.org/fred/series/observations", "fred_api",
                params={"series_id": sid, "api_key": key, "file_type": "json", "observation_start": start},
                tries=2, timeout=(5, 20))
        if r:
            try:
                out = [(o["date"], fnum(o["value"])) for o in r.json().get("observations", [])]
                out = [(d, v) for d, v in out if v is not None]
                if out:
                    return out
            except (ValueError, KeyError):
                pass
    if not RELAY["ok"] and BREAKER.get("fred", 0) == 0 and STATUS.get("fred", {}).get("ok", 0) == 0 \
            and STATUS.get("fred", {}).get("fail", 0) >= 2:
        return None     # direct FRED does not answer GitHub's servers; do not wait on it
    r = get("https://fred.stlouisfed.org/graph/fredgraph.csv", "fred",
            params={"id": sid, "cosd": start}, tries=1, timeout=(5, 12) if not RELAY["ok"] else (6, 30))
    if not r:
        return None
    out = []
    rd = csv.reader(io.StringIO(r.text))
    next(rd, None)
    for row in rd:
        if len(row) < 2:
            continue
        v = fnum(row[1])
        if v is not None:
            out.append((row[0][:10], v))
    if not out:
        note("fred", False, f"empty {sid}")
    return out or None


# ------------------------------------------------------------------ US Treasury yield curve
TENORS = [("1 Mo", "1M", 1 / 12), ("1.5 Month", "6W", 1.5 / 12), ("2 Mo", "2M", 2 / 12), ("3 Mo", "3M", 0.25),
          ("4 Mo", "4M", 4 / 12), ("6 Mo", "6M", 0.5), ("1 Yr", "1Y", 1), ("2 Yr", "2Y", 2), ("3 Yr", "3Y", 3),
          ("5 Yr", "5Y", 5), ("7 Yr", "7Y", 7), ("10 Yr", "10Y", 10), ("20 Yr", "20Y", 20), ("30 Yr", "30Y", 30)]


def treasury_curve_year(year: int):
    url = (f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
           f"daily-treasury-rates.csv/{year}/all")
    r = get(url, "treasury", params={"type": "daily_treasury_yield_curve",
                                     "field_tdr_date_value": str(year), "page": "", "_format": "csv"},
            tries=3, timeout=40)
    if not r:
        return None
    rows = {}
    rd = csv.DictReader(io.StringIO(r.text))
    for row in rd:
        try:
            d = datetime.strptime(row.get("Date", ""), "%m/%d/%Y").date().isoformat()
        except ValueError:
            continue
        rows[d] = {short: fnum(row.get(col)) for col, short, _ in TENORS}
    return rows or None


# ------------------------------------------------------------------ crypto (Coinbase, public)
def coinbase(product: str):
    r = get(f"https://api.exchange.coinbase.com/products/{product}/stats", "coinbase", tries=2)
    if not r:
        return None
    try:
        d = r.json()
        last, open_ = fnum(d.get("last")), fnum(d.get("open"))
        if last is None:
            return None
        return {"price": last, "prev": open_, "time": int(time.time()), "spark": [], "src": "coinbase",
                "note": "24h change"}
    except ValueError:
        return None


def coinbase_daily(product: str):
    r = get(f"https://api.exchange.coinbase.com/products/{product}/candles", "coinbase",
            params={"granularity": 86400}, tries=2)
    if not r:
        return None
    try:
        rows = r.json()
        out = sorted((datetime.fromtimestamp(x[0], timezone.utc).date().isoformat(), float(x[4])) for x in rows)
        return out or None
    except (ValueError, TypeError, IndexError):
        return None


# ------------------------------------------------------------------ Earnings calendars
def nasdaq_earnings(day: date):
    r = get("https://api.nasdaq.com/api/calendar/earnings", "nasdaq",
            params={"date": day.isoformat()},
            headers={"Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com",
                     "Referer": "https://www.nasdaq.com/"}, tries=2, timeout=20)
    if not r:
        return None
    try:
        rows = ((r.json().get("data") or {}).get("rows")) or []
    except ValueError:
        note("nasdaq", False, "bad json")
        return None
    out = []
    for x in rows:
        t = (x.get("time") or "")
        when = "bmo" if "pre" in t else "amc" if "after" in t else ""
        out.append({"symbol": (x.get("symbol") or "").strip().upper(), "name": x.get("name") or "",
                    "when": when, "eps_est": fnum(x.get("epsForecast")), "n_est": fnum(x.get("noOfEsts")),
                    "eps_ly": fnum(x.get("lastYearEPS")), "mcap": fnum(x.get("marketCap")),
                    "fq": x.get("fiscalQuarterEnding") or ""})
    return out


CONTACT = {"email": ""}               # set by build.py; SEC asks for a contact in every request
_CIK: dict[str, int] = {}


def sec_report_dates(sym: str):
    """Past earnings report dates from SEC 8-K filings (item 2.02, results of operations), newest 12."""
    if not CONTACT["email"]:
        return []
    h = {"User-Agent": f"FMD market dashboard {CONTACT['email']}"}
    try:
        if not _CIK:
            r = get("https://www.sec.gov/files/company_tickers.json", "sec", headers=h, tries=2, timeout=(6, 30))
            if not r:
                return []
            for x in r.json().values():
                _CIK.setdefault(str(x["ticker"]).upper().replace("-", "."), int(x["cik_str"]))
        cik = _CIK.get(sym.upper().replace("-", "."))
        if not cik:
            return []
        time.sleep(0.15)                  # SEC allows 10 requests a second
        r = get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", "sec", headers=h, tries=2, timeout=(6, 30))
        rec = ((r.json().get("filings") or {}).get("recent") or {}) if r else {}
        days = sorted({date.fromisoformat(d) for f, d, i in zip(rec.get("form") or [], rec.get("filingDate") or [], rec.get("items") or [])
                       if f == "8-K" and "2.02" in (i or "")})
    except (ValueError, KeyError, TypeError, AttributeError):
        note("sec", False, f"bad data {sym}")
        return []
    # an early (pre-announced) result is followed by the full report within weeks: keep the full report
    keep = [d for i, d in enumerate(days) if i + 1 == len(days) or (days[i + 1] - d).days > 45]
    return keep[-12:]


def finnhub_earnings(start: date, end: date):
    key = os.environ.get("FINNHUB_API_KEY", "").strip()
    if not key:
        return None
    r = get("https://finnhub.io/api/v1/calendar/earnings", "finnhub",
            params={"from": start.isoformat(), "to": end.isoformat(), "token": key}, tries=2, timeout=30)
    if not r:
        return None
    try:
        rows = r.json().get("earningsCalendar") or []
    except ValueError:
        return None
    out = []
    for x in rows:
        h = (x.get("hour") or "").lower()
        out.append({"date": x.get("date"), "symbol": (x.get("symbol") or "").upper(), "name": "",
                    "when": h if h in ("bmo", "amc") else "", "eps_est": fnum(x.get("epsEstimate")),
                    "rev_est": fnum(x.get("revenueEstimate")), "mcap": None, "fq": f"Q{x.get('quarter')} {x.get('year')}"})
    return out


# ------------------------------------------------------------------ Official calendars
def bls_ics(contact: str):
    for ua in (UA, f"FMD market dashboard ({contact})"):
        r = get("https://www.bls.gov/schedule/news_release/bls.ics", "bls",
                headers={"User-Agent": ua, "Accept": "text/calendar,*/*"}, tries=1, timeout=25)
        if r and "BEGIN:VCALENDAR" in r.text:
            return parse_ics(r.text)
    return None


def parse_ics(text: str):
    text = re.sub(r"\r?\n[ \t]", "", text)  # unfold lines
    out = []
    for block in text.split("BEGIN:VEVENT")[1:]:
        summ = re.search(r"^SUMMARY[^:]*:(.*)$", block, re.M)
        dts = re.search(r"^DTSTART([^:]*):(\d{8})(?:T(\d{4})\d{0,2}(Z?))?", block, re.M)
        if not (summ and dts):
            continue
        ymd, hm, z = dts.group(2), dts.group(3), dts.group(4)
        d = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
        t = None
        if hm:
            if z:  # UTC -> Eastern
                x = datetime(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:]), int(hm[:2]), int(hm[2:]),
                             tzinfo=timezone.utc).astimezone(ET)
                d, t = x.date().isoformat(), x.strftime("%H:%M")
            else:
                t = f"{hm[:2]}:{hm[2:]}"
        out.append({"date": d, "time": t, "summary": summ.group(1).strip().replace("\\,", ",")})
    return out


def fed_calendar():
    r = get("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm", "fed", tries=2, timeout=30)
    if not r:
        return None
    html = r.text
    months = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                          "August", "September", "October", "November", "December"], 1)}
    out = []
    parts = re.split(r">\s*(\d{4}) FOMC Meetings\s*<", html)
    for i in range(1, len(parts) - 1, 2):
        year = int(parts[i])
        body = parts[i + 1]
        for m, d in re.findall(r'fomc-meeting__month[^>]*>\s*(?:<strong>)?\s*([A-Za-z/]+)\s*(?:</strong>)?.*?'
                               r'fomc-meeting__date[^>]*>\s*([0-9\-*()A-Za-z ]+?)\s*<', body, re.S):
            mm = m.split("/")[-1]
            if mm not in months:
                continue
            days = re.findall(r"\d+", d)
            if not days:
                continue
            day2 = int(days[-1])
            mon = months[mm]
            out.append({"date": f"{year}-{mon:02d}-{day2:02d}", "sep": "*" in d,
                        "unscheduled": "unscheduled" in d.lower() or "notation" in d.lower()})
    return out or None


def treasury_auctions():
    r = get("https://www.treasurydirect.gov/TA_WS/securities/upcoming", "treasurydirect",
            params={"format": "json"}, tries=2, timeout=30)
    if not r:
        return None
    try:
        rows = r.json()
    except ValueError:
        return None
    out = []
    for x in rows or []:
        typ = x.get("securityType") or ""
        term = x.get("securityTerm") or ""
        if typ not in ("Note", "Bond", "TIPS") and "TIPS" not in (x.get("type") or ""):
            continue
        d = (x.get("auctionDate") or "")[:10]
        if d:
            out.append({"date": d, "term": term, "type": typ, "tips": x.get("inflationIndexSecurity") == "Yes",
                        "reopening": x.get("reopening") == "Yes", "amount": fnum(x.get("offeringAmount"))})
    return out


# ------------------------------------------------------------------ News
def rss(url: str, src: str, limit: int = 30):
    r = get(url, src, tries=2, timeout=20)
    if not r:
        return []
    try:
        root = ET_XML.fromstring(r.content)
    except ET_XML.ParseError:
        note(src, False, "bad xml")
        return []
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        pub = it.findtext("pubDate") or ""
        ts = None
        try:
            from email.utils import parsedate_to_datetime
            ts = int(parsedate_to_datetime(pub).timestamp())
        except (TypeError, ValueError, IndexError):
            pass
        source = it.findtext("source") or ""
        if title and link:
            out.append({"title": title, "url": link, "ts": ts, "source": source.strip()})
        if len(out) >= limit:
            break
    return out


def hn_front():
    r = get("https://hn.algolia.com/api/v1/search", "hackernews", params={"tags": "front_page", "hitsPerPage": 40})
    if r:
        try:
            out = []
            for h in r.json().get("hits", []):
                out.append({"title": h.get("title"), "url": h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                            "comments_url": f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                            "points": h.get("points"), "comments": h.get("num_comments"),
                            "ts": h.get("created_at_i"), "source": "Hacker News"})
            if out:
                return out
        except ValueError:
            pass
    items = rss("https://news.ycombinator.com/rss", "hackernews")
    for x in items:
        x["source"] = "Hacker News"
    return items


# ------------------------------------------------------------------ Sift (S&P 500 universe)
def sift_csv(base: str, name: str):
    r = get(base.rstrip("/") + "/" + name, "sift", tries=2, timeout=40)
    if not r:
        return None
    return list(csv.DictReader(io.StringIO(r.text)))


def now_et() -> datetime:
    return datetime.now(timezone.utc).astimezone(ET)
