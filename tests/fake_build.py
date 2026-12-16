"""Run the full FMD build offline with synthetic data (for app previews and tests).

  python tests/fake_build.py --out sample
Prices are made up, anchored near the Dec 15, 2026 brief levels. Do not use them for anything else.
"""
import json
import math
import random
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import sources as src  # noqa: E402

random.seed(7)
ANCHOR = {"^GSPC": 6893.46, "^NDX": 25728.48, "^DJI": 47120.0, "^RUT": 2585.55, "^IXIC": 23106.43, "^SOX": 8840.19,
          "ES=F": 6935.0, "NQ=F": 25975.0, "YM=F": 47400.0, "RTY=F": 2601.0, "^VIX": 25.40, "^VIX9D": 26.9,
          "^VIX3M": 25.83, "^VIX6M": 25.1, "^VIX1Y": 24.6, "^VVIX": 102.8, "^SKEW": 135.6, "^VXN": 29.1,
          "^MOVE": 92.4, "^TNX": 4.84, "^FVX": 4.62, "^TYX": 5.01, "^IRX": 4.11, "DX-Y.NYB": 105.76,
          "EURUSD=X": 1.0412, "JPY=X": 161.9, "GC=F": 3738.1, "SI=F": 42.77, "HG=F": 4.71, "CL=F": 76.61,
          "BZ=F": 80.2, "NG=F": 3.12, "BTC-USD": 45300, "ETH-USD": 2410, "SPY": 688.2, "QQQ": 627.4,
          "IWM": 256.1, "RSP": 181.3, "SOXX": 128.40, "SMH": 241.0, "TLT": 86.4, "HYG": 76.2, "LQD": 104.3,
          "GLD": 339.13, "GDX": 52.4, "XLK": 251.0, "XLC": 101.2, "XLY": 214.0, "XLP": 79.3, "XLE": 88.1,
          "XLF": 49.7, "XLV": 141.0, "XLI": 139.5, "XLB": 86.0, "XLRE": 40.1, "XLU": 79.9}
DRIFT = {"^GSPC": -0.0004, "^NDX": -0.0006, "SOXX": -0.0012, "GC=F": -0.0008}


def walk(sym, n, end_px, vol=0.011):
    r = random.Random(hash(sym) % 10000)
    xs = [end_px]
    for _ in range(n - 1):
        xs.append(xs[-1] / math.exp(r.gauss(DRIFT.get(sym, 0.0002), vol)))
    return xs[::-1]


def fake_chart(sym, range_="2y", interval="1d", prepost=False):
    end = ANCHOR.get(sym)
    if end is None:
        end = 50 + (hash(sym) % 400)
    vol = 0.03 if "VIX" in sym else 0.004 if sym in ("^TNX", "^FVX", "^TYX", "^IRX", "EURUSD=X") else 0.012
    now = datetime(2026, 12, 16, 11, 30, tzinfo=src.ET)
    if interval == "1d":
        n = 500 if range_ == "2y" else 22
        days, d = [], now.date()
        while len(days) < n:
            if d.weekday() < 5:
                days.append(d)
            d -= timedelta(days=1)
        days = days[::-1]
        closes = walk(sym, n, end, vol)
        ts = [int(datetime(x.year, x.month, x.day, 16, 0, tzinfo=src.ET).timestamp()) for x in days]
        prev_close = closes[-2]
        return {"meta": {"regularMarketPrice": closes[-1], "chartPreviousClose": prev_close,
                         "regularMarketTime": ts[-1], "exchangeTimezoneName": "America/New_York"},
                "timestamp": ts, "indicators": {"quote": [{"close": closes}]}}
    # intraday 5m
    start = now.replace(hour=9, minute=30)
    pts = 24
    closes = walk(sym + "i", pts, end * (1 + random.Random(hash(sym)).gauss(0.004, 0.004)), vol / 6)
    ts = [int((start + timedelta(minutes=5 * i)).timestamp()) for i in range(pts)]
    return {"meta": {"regularMarketPrice": closes[-1], "chartPreviousClose": end, "regularMarketTime": ts[-1],
                     "exchangeTimezoneName": "America/New_York"},
            "timestamp": ts, "indicators": {"quote": [{"close": closes}]}}


def fake_options(sym):
    eq = sym not in ("_SPX", "QQQ")
    spot = 6893.46 * 1.006 if sym == "_SPX" else 627.4 if sym == "QQQ" else ANCHOR.get(sym, 50 + (hash(sym) % 400))
    step = 25 if sym == "_SPX" else 5 if spot > 150 else 1 if spot > 40 else 0.5
    today = date(2026, 12, 16)
    exps = [today, today + timedelta(days=2), today + timedelta(days=9), date(2027, 1, 15), date(2027, 2, 19)]
    if eq:
        exps = [date(2026, 12, 18), date(2026, 12, 24), date(2026, 12, 31), date(2027, 1, 8), date(2027, 1, 15)]
    opts = []
    r = random.Random(3)
    for e in exps:
        T = max((e - today).days, 0.3) / 365
        ks = [round(spot * 0.85 // step * step + i * step, 2) for i in range(int(spot * 0.3 / step) + 1)]
        for k in ks:
            for cp in "CP":
                iv = (0.55 if eq else 0.24) + 0.6 * max(0, (spot - k) / spot) - 0.1 * max(0, (k - spot) / spot)
                d1 = (math.log(spot / k) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))
                g = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (spot * iv * math.sqrt(T))
                oi = int(abs(r.gauss(0, 1)) * 3000 * math.exp(-abs(k / spot - (0.97 if cp == "P" else 1.03)) * 20))
                if k % 100 == 0:
                    oi *= 3
                root = ("SPX" if (e.day >= 15 and e.day <= 21 and e.weekday() == 4) else "SPXW") if sym == "_SPX" else sym
                from math import erf
                nd = lambda x: 0.5 * (1 + erf(x / math.sqrt(2)))
                d2 = d1 - iv * math.sqrt(T)
                px = spot * nd(d1) - k * nd(d2) if cp == "C" else k * nd(-d2) - spot * nd(-d1)
                px = max(px, 0.01)
                opts.append({"option": f"{root}{e.strftime('%y%m%d')}{cp}{int(round(k * 1000)):08d}", "iv": iv, "gamma": g,
                             "open_interest": oi, "volume": int(oi * r.random() * (3 if e == today else 0.5)),
                             "bid": round(px * 0.97, 2), "ask": round(px * 1.03, 2), "last_trade_price": round(px, 2)})
    return {"timestamp": "2026-12-16 11:15:00", "data": {"current_price": spot, "options": opts}}


def fake_fred(sid, start="2015-01-01"):
    out = []
    d = date(2020, 1, 1)
    base = {"CPIAUCNS": 300, "CPILFENS": 305, "CPIAUCSL": 300, "CPILFESL": 305, "PCEPI": 120, "PCEPILFE": 121,
            "PAYEMS": 150000, "UNRATE": 4.4, "ICSA": 228000, "JTSJOL": 7100, "CES0500000003": 35,
            "SAHMREALTIME": 0.3, "A191RL1Q225SBEA": 1.9, "RSAFS": 700000, "INDPRO": 103, "UMCSENT": 61,
            "BAMLH0A0HYM2": 3.8, "BAMLC0A0CM": 1.05, "NFCI": -0.38, "WALCL": 6.4e6, "RRPONTSYD": 95,
            "WTREGEN": 780000, "MORTGAGE30US": 6.9, "DTWEXBGS": 128, "T10YIE": 2.41, "DFEDTARL": 4.0,
            "DFEDTARU": 4.25, "DFF": 4.08, "IORB": 4.15, "SOFR": 4.1}
    r = random.Random(hash(sid) % 1000)
    if sid == "FEDTARMD":
        return [("2026-01-01", 4.1), ("2027-01-01", 3.6), ("2028-01-01", 3.4), ("2029-01-01", 3.1)]
    if sid == "FEDTARMDLR":
        return [("2026-12-09", 3.0)]
    freq = "q" if sid.startswith("A191") else "w" if sid in ("ICSA", "NFCI", "WALCL", "WTREGEN", "MORTGAGE30US") else \
        "d" if sid in ("BAMLH0A0HYM2", "BAMLC0A0CM", "T10YIE", "DFF", "RRPONTSYD", "DTWEXBGS", "IORB", "SOFR",
                       "DFEDTARL", "DFEDTARU") or sid.startswith("DGS") else "m"
    v = base.get(sid, 4.0)
    trend = 1.0025 if sid.startswith(("CPI", "PCE", "CES")) else 1.0012 if sid in ("PAYEMS", "RSAFS", "INDPRO") else 1.0
    while d <= date(2026, 12, 15):
        if sid in ("DFEDTARL", "DFEDTARU", "DFF", "IORB", "SOFR"):
            val = v
        elif trend != 1.0:
            v *= trend * (1 + r.gauss(0, 0.0012))
            val = v
        else:
            v = v + r.gauss(0, abs(base.get(sid, 4)) * 0.01)
            val = v
        out.append((d.isoformat(), val))
        d += timedelta(days={"d": 1, "w": 7, "m": 31, "q": 92}[freq])
        if freq == "m":
            d = d.replace(day=1)
        if freq == "q":
            d = date(d.year, ((d.month - 1) // 3) * 3 + 1, 1)
    return out


def fake_treasury(year):
    rows = {}
    d = date(year, 1, 2)
    base = [4.12, 4.11, 4.1, 4.11, 4.09, 4.05, 3.98, 3.92, 3.97, 4.18, 4.36, 4.84, 5.1, 5.01]
    r = random.Random(year)
    shift = 0.0
    while d <= min(date(year, 12, 31), date(2026, 12, 15)):
        if d.weekday() < 5:
            shift += r.gauss(0, 0.02)
            rows[d.isoformat()] = {s: round(b + shift * (0.5 + i / 20) - (0.3 if year == 2025 else 0) * (i < 6), 3)
                                   for i, ((_, s, _), b) in enumerate(zip(src.TENORS, base))}
        d += timedelta(days=1)
    return rows


def fake_earn(day):
    r = random.Random(day.toordinal())
    pool = [("MU", "Micron Technology", "amc", 1.92), ("FDX", "FedEx", "amc", 4.05), ("NKE", "Nike", "amc", 0.62),
            ("KMX", "CarMax", "bmo", 0.65), ("PAYX", "Paychex", "bmo", 1.24), ("CCL", "Carnival", "bmo", 0.25),
            ("ACN", "Accenture", "bmo", 3.71), ("GIS", "General Mills", "bmo", 1.22), ("ORCL", "Oracle", "amc", 1.65),
            ("ADBE", "Adobe", "amc", 5.4), ("LEN", "Lennar", "amc", 3.9), ("DRI", "Darden", "bmo", 2.1)]
    n = r.randint(0, 4)
    return [{"symbol": s, "name": nm, "when": w, "eps_est": e, "n_est": 12, "eps_ly": e * 0.9,
             "mcap": r.choice([45e9, 120e9, 380e9]), "fq": "Nov/2026"} for s, nm, w, e in r.sample(pool, n)]


def fake_rss(url, src_name, limit=30):
    heads = ["Stocks rebound as chipmakers lead pre-market gains", "Retail sales flat in November, below forecasts",
             "Treasury yields edge lower ahead of Fed speakers", "Micron earnings preview: what to watch",
             "Gold climbs as dollar eases from 21-month high", "Oil slides to four-month low on supply worries",
             "Bank of Japan decision Friday puts yen carry trade in focus",
             "Quad witching Friday: $5 trillion in options set to expire"]
    now = int(datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc).timestamp())
    return [{"title": h, "url": "https://finance.yahoo.com/", "ts": now - i * 1800, "source": "Yahoo Finance"}
            for i, h in enumerate(heads)][:limit]


def fake_hn():
    t = ["Show HN: A tiny SQLite-backed market data cache", "The economics of GPU clusters in 2026",
         "Why bond markets are pricing a policy error", "A visual guide to options gamma"]
    return [{"title": x, "url": "https://news.ycombinator.com/", "comments_url": "https://news.ycombinator.com/",
             "points": 300 - i * 40, "comments": 120 - i * 20, "ts": 1797420000 - i * 3600, "source": "Hacker News"}
            for i, x in enumerate(t)]


def fake_sift(base, name):
    import csv
    import io
    import subprocess
    sift = Path("/home/claude/mach1rcode/sift")
    if name == "sp500_constituents.csv":
        text = (sift / "pipeline" / "sp500_constituents.csv").read_text()
    else:
        text = subprocess.run(["git", "-C", str(sift), "show", "FETCH_HEAD:screen.csv"], capture_output=True,
                              text=True).stdout
    return list(csv.DictReader(io.StringIO(text)))


def fake_auctions():
    return [{"date": "2026-12-17", "term": "5-Year", "type": "Note", "tips": True, "reopening": False, "amount": 24e9},
            {"date": "2026-12-22", "term": "2-Year", "type": "Note", "tips": False, "reopening": False, "amount": 69e9},
            {"date": "2026-12-23", "term": "5-Year", "type": "Note", "tips": False, "reopening": False, "amount": 70e9},
            {"date": "2026-12-29", "term": "7-Year", "type": "Note", "tips": False, "reopening": False, "amount": 44e9}]


def patch(fixed_now):
    src.yahoo_chart = fake_chart
    src.cboe_options = fake_options
    src.fred_series = fake_fred
    src.treasury_curve_year = fake_treasury
    src.nasdaq_earnings = fake_earn
    src.rss = fake_rss
    src.hn_front = fake_hn
    src.sift_csv = fake_sift
    src.treasury_auctions = fake_auctions
    src.bls_ics = lambda c: None
    src.fed_calendar = lambda: None
    src.coinbase = lambda p: None
    src.now_et = lambda: fixed_now
    src.probes = lambda: {"fake": {"code": 200}}
    src.relay_check = lambda: {"configured": False}
    src.pdg_quote = lambda sym: None
    src.nasdaq_hist = lambda *a, **k: None
    src.coinbase_daily = lambda p: None
    import options
    options.past_report_dates = lambda sym: [date(2025, 12, 17), date(2026, 3, 18), date(2026, 6, 24), date(2026, 9, 23)]


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="sample")
    ap.add_argument("--prev", default="/nonexistent")
    ap.add_argument("--now", default="2026-12-16T11:30")
    a, rest = ap.parse_known_args()
    patch(datetime.fromisoformat(a.now).replace(tzinfo=src.ET))
    import build
    sys.argv = ["build.py", "--prev", a.prev, "--out", a.out, "--force", "all"] + rest
    build.main()
