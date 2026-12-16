"""Quotes, technicals, sectors, cross-asset, volatility curve and dealer gamma."""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone

import numpy as np

import sources as src

# key: label, group, yahoo, cboe, fred, unit ("pct" = yield in %, change shown in bp)
U = [
    ("SPX", "S&P 500", "index", "^GSPC", "_SPX", "SP500", None),
    ("NDX", "Nasdaq 100", "index", "^NDX", "_NDX", "NASDAQ100", None),
    ("DJI", "Dow Jones", "index", "^DJI", None, "DJIA", None),
    ("RUT", "Russell 2000", "index", "^RUT", "_RUT", None, None),
    ("COMP", "Nasdaq Composite", "index", "^IXIC", None, "NASDAQCOM", None),
    ("SOX", "PHLX Semiconductor", "index", "^SOX", None, None, None),
    ("ES", "S&P 500 futures", "futures", "ES=F", None, None, None),
    ("NQ", "Nasdaq 100 futures", "futures", "NQ=F", None, None, None),
    ("YM", "Dow futures", "futures", "YM=F", None, None, None),
    ("RTY", "Russell 2000 futures", "futures", "RTY=F", None, None, None),
    ("VIX", "VIX", "vol", "^VIX", "_VIX", "VIXCLS", None),
    ("VIX9D", "VIX 9-day", "vol", "^VIX9D", "_VIX9D", None, None),
    ("VIX3M", "VIX 3-month", "vol", "^VIX3M", "_VIX3M", "VXVCLS", None),
    ("VIX6M", "VIX 6-month", "vol", "^VIX6M", "_VIX6M", None, None),
    ("VIX1Y", "VIX 1-year", "vol", "^VIX1Y", "_VIX1Y", None, None),
    ("VVIX", "VVIX", "vol", "^VVIX", "_VVIX", None, None),
    ("SKEW", "Cboe SKEW", "vol", "^SKEW", "_SKEW", None, None),
    ("VXN", "Nasdaq 100 VIX", "vol", "^VXN", "_VXN", "VXNCLS", None),
    ("MOVE", "MOVE (bond vol)", "vol", "^MOVE", None, None, None),
    ("TNX", "10-yr yield", "rates", "^TNX", None, "DGS10", "pct"),
    ("FVX", "5-yr yield", "rates", "^FVX", None, "DGS5", "pct"),
    ("TYX", "30-yr yield", "rates", "^TYX", None, "DGS30", "pct"),
    ("IRX", "13-wk bill", "rates", "^IRX", None, "DTB3", "pct"),
    ("DXY", "US dollar (DXY)", "fx", "DX-Y.NYB", None, None, None),
    ("EURUSD", "EUR/USD", "fx", "EURUSD=X", None, "DEXUSEU", None),
    ("USDJPY", "USD/JPY", "fx", "JPY=X", None, "DEXJPUS", None),
    ("GOLD", "Gold", "commod", "GC=F", None, None, None),
    ("SILVER", "Silver", "commod", "SI=F", None, None, None),
    ("COPPER", "Copper", "commod", "HG=F", None, None, None),
    ("WTI", "WTI crude", "commod", "CL=F", None, "DCOILWTICO", None),
    ("BRENT", "Brent crude", "commod", "BZ=F", None, "DCOILBRENTEU", None),
    ("NATGAS", "Natural gas", "commod", "NG=F", None, None, None),
    ("BTC", "Bitcoin", "crypto", "BTC-USD", None, "CBBTCUSD", None),
    ("ETH", "Ether", "crypto", "ETH-USD", None, "CBETHUSD", None),
    ("SPY", "SPDR S&P 500", "etf", "SPY", "SPY", None, None),
    ("QQQ", "Invesco QQQ", "etf", "QQQ", "QQQ", None, None),
    ("IWM", "iShares Russell 2000", "etf", "IWM", "IWM", None, None),
    ("RSP", "S&P 500 Equal Weight", "etf", "RSP", "RSP", None, None),
    ("SOXX", "iShares Semiconductor", "etf", "SOXX", "SOXX", None, None),
    ("SMH", "VanEck Semiconductor", "etf", "SMH", "SMH", None, None),
    ("TLT", "20+ yr Treasuries", "etf", "TLT", "TLT", None, None),
    ("HYG", "High-yield bonds", "etf", "HYG", "HYG", None, None),
    ("LQD", "IG corporate bonds", "etf", "LQD", "LQD", None, None),
    ("GLD", "SPDR Gold", "etf", "GLD", "GLD", None, None),
    ("GDX", "Gold miners", "etf", "GDX", "GDX", None, None),
]
SECTORS = [("XLK", "Technology"), ("XLC", "Communication"), ("XLY", "Cons. discretionary"),
           ("XLP", "Cons. staples"), ("XLE", "Energy"), ("XLF", "Financials"), ("XLV", "Health care"),
           ("XLI", "Industrials"), ("XLB", "Materials"), ("XLRE", "Real estate"), ("XLU", "Utilities")]
for t, n in SECTORS:
    U.append((t, n, "sector", t, t, None, None))
COINBASE = {"BTC": "BTC-USD", "ETH": "ETH-USD"}
TECH = {"SPX", "NDX", "SOXX", "GOLD", "RUT", "BTC", "SOX", "COMP"}
NASDAQ = {"SPX": ("SPX", "index"), "NDX": ("NDX", "index"), "COMP": ("COMP", "index"), "RUT": ("RUT", "index"),
          "DJI": ("DJI", "index"), "SOX": ("SOX", "index")}
for _k in ("SPY", "QQQ", "IWM", "RSP", "SOXX", "SMH", "TLT", "HYG", "LQD", "GLD", "GDX"):
    NASDAQ[_k] = (_k, "etf")
for _t, _n in SECTORS:
    NASDAQ[_t] = (_t, "etf")
UNIVERSE = {u[0]: dict(key=u[0], label=u[1], group=u[2], yahoo=u[3], cboe=u[4], fred=u[5], unit=u[6]) for u in U}


def _fix_yield(key, v):
    if v is None:
        return None
    if UNIVERSE[key]["unit"] == "pct" and v > 20:   # some feeds quote yield x10
        return v / 10
    return v


# ------------------------------------------------------------------ history
def fetch_history(key: str):
    """Daily closes [(date, close)], newest last, about 2 years."""
    u = UNIVERSE[key]
    rows = None
    if u["yahoo"]:
        rows, _ = src.yahoo_daily(u["yahoo"], "2y")
    if not rows and key in COINBASE:
        rows = src.coinbase_daily(COINBASE[key])
    if not rows and u["cboe"]:
        rows = src.cboe_daily(u["cboe"])
    if not rows and key in NASDAQ:
        rows = src.nasdaq_hist(*NASDAQ[key])
    if not rows and u["fred"]:
        start = (date.today() - timedelta(days=760)).isoformat()
        rows = src.fred_series(u["fred"], start)
    if rows:
        rows = [(d, _fix_yield(key, c)) for d, c in rows]
        return {"d": [r[0] for r in rows][-520:], "c": [r[1] for r in rows][-520:]}
    return None


def fetch_quote(key: str):
    u = UNIVERSE[key]
    q = None
    if key in COINBASE:
        q = src.coinbase(COINBASE[key])
    if not q and u["yahoo"]:
        q = src.yahoo_intraday(u["yahoo"], prepost=u["group"] in ("futures", "crypto", "fx", "commod"))
    if not q and src.PROXY["url"]:
        q = src.pdg_quote(u["yahoo"])
    if not q and u["cboe"]:
        q = src.cboe_quote(u["cboe"])
    if q:
        q["price"] = _fix_yield(key, q["price"])
        q["prev"] = _fix_yield(key, q.get("prev"))
        if q.get("spark"):
            q["spark"] = [_fix_yield(key, x) for x in q["spark"]]
    return q


# ------------------------------------------------------------------ technicals
def sma(c, n):
    return sum(c[-n:]) / n if len(c) >= n else None


def rsi(c, n=14):
    if len(c) < n + 1:
        return None
    gains, losses = [], []
    for a, b in zip(c[:-1], c[1:]):
        ch = b - a
        gains.append(max(ch, 0))
        losses.append(max(-ch, 0))
    ag = sum(gains[:n]) / n
    al = sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag = (ag * (n - 1) + g) / n
        al = (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def ret(c, n):
    if len(c) > n and c[-1 - n]:
        return c[-1] / c[-1 - n] - 1
    return None


def technicals_from_quote(q, today):
    """When no daily history is available: use the averages and range that Yahoo reports."""
    if not q:
        return {}
    p = q["price"]
    out = {k: q.get(k) for k in ("ma50", "ma200", "hi52", "lo52") if q.get(k)}
    if out.get("ma50"):
        out["vs50"] = p / out["ma50"] - 1
    if out.get("ma200"):
        out["vs200"] = p / out["ma200"] - 1
    if out.get("hi52"):
        out["off_hi"] = p / out["hi52"] - 1
    mo = q.get("monthly") or []
    prior = [c for d, c in mo if d[:4] < str(today.year)]
    if prior:
        out["ytd"] = p / prior[-1] - 1
    if len(mo) >= 13:
        out["r1y"] = p / mo[-13][1] - 1
    if len(mo) >= 4:
        out["r3m"] = p / mo[-4][1] - 1
    out["approx"] = True
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in out.items()}


def technicals(hist, quote, today: date):
    if not hist:
        return technicals_from_quote(quote, today)
    d, c = list(hist["d"]), list(hist["c"])
    price = quote["price"] if quote else c[-1]
    qdate = None
    if quote and quote.get("time"):
        qdate = datetime.fromtimestamp(quote["time"], src.ET).date().isoformat()
    # put the live price in as today's close
    if qdate and d and qdate > d[-1]:
        d.append(qdate)
        c.append(price)
    elif d:
        c[-1] = price if (qdate == d[-1] or qdate is None) else c[-1]
    out = {"ma20": sma(c, 20), "ma50": sma(c, 50), "ma200": sma(c, 200), "rsi14": rsi(c[-120:]),
           "r1w": ret(c, 5), "r1m": ret(c, 21), "r3m": ret(c, 63), "r1y": ret(c, 252)}
    ys = str(today.year)
    prior = [cc for dd, cc in zip(d, c) if dd < ys]
    out["ytd"] = (c[-1] / prior[-1] - 1) if prior else None
    w = c[-252:]
    out["hi52"], out["lo52"] = max(w), min(w)
    out["off_hi"] = c[-1] / out["hi52"] - 1 if out["hi52"] else None
    if out["ma200"]:
        out["vs200"] = c[-1] / out["ma200"] - 1
    if out["ma50"]:
        out["vs50"] = c[-1] / out["ma50"] - 1
    if len(c) > 21:
        lr = [math.log(b / a) for a, b in zip(c[-22:-1], c[-21:]) if a and b and a > 0 and b > 0]
        if len(lr) > 5:
            m = sum(lr) / len(lr)
            out["rv20"] = math.sqrt(sum((x - m) ** 2 for x in lr) / (len(lr) - 1)) * math.sqrt(252) * 100
    # golden / death cross: last change of sign of MA50 - MA200
    if len(c) >= 260:
        state, last_cross = None, None
        for i in range(200, len(c) + 1):
            m50 = sum(c[i - 50:i]) / 50
            m200 = sum(c[i - 200:i]) / 200
            s = m50 > m200
            if state is not None and s != state:
                last_cross = (d[i - 1], "golden" if s else "death")
            state = s
        out["cross"] = {"state": "golden" if state else "death", "last": last_cross}
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in out.items()}


# ------------------------------------------------------------------ dealer gamma (GEX)
OPT_RE = re.compile(r"^([A-Z]+?)(W?)(\d{6})([CP])(\d{8})$")


def _norm_pdf(x):
    return np.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def compute_gex(chain: dict, label: str, now=None, max_days: int = 70):
    """Dealer gamma exposure from a Cboe delayed option chain.
    Convention (the usual public model): dealers are long calls and short puts.
    GEX per 1% move = gamma x OI x 100 x S^2 x 0.01; calls +, puts -."""
    data = (chain or {}).get("data") or {}
    spot = src.fnum(data.get("current_price")) or src.fnum(data.get("close"))
    opts = data.get("options") or []
    if not spot or not opts:
        return None
    now = now or datetime.now(timezone.utc)
    rows = []
    vol_total = vol_0dte = call_vol = put_vol = call_oi = put_oi = 0.0
    today_et = now.astimezone(src.ET).date()
    for o in opts:
        m = OPT_RE.match(o.get("option") or "")
        if not m:
            continue
        root, weekly, ymd, cp, k = m.groups()
        exp = date(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:6]))
        days = (exp - today_et).days
        if days < 0:
            continue
        strike = int(k) / 1000
        oi = src.fnum(o.get("open_interest")) or 0
        vol = src.fnum(o.get("volume")) or 0
        iv = src.fnum(o.get("iv")) or 0
        g = src.fnum(o.get("gamma")) or 0
        vol_total += vol
        if days == 0:
            vol_0dte += vol
        if cp == "C":
            call_vol += vol
            call_oi += oi
        else:
            put_vol += vol
            put_oi += oi
        if days > max_days or oi <= 0:
            continue
        am = (root in ("SPX", "NDX", "RUT") and not weekly)
        exp_dt = datetime(exp.year, exp.month, exp.day, 9 if am else 16, 30 if am else 0, tzinfo=src.ET)
        t = max((exp_dt - now).total_seconds() / (365 * 86400), 1 / (365 * 24))
        rows.append((strike, 1 if cp == "C" else -1, oi, iv, g, t, exp.isoformat(), am))
    if not rows:
        return None
    K = np.array([r[0] for r in rows])
    sign = np.array([r[1] for r in rows])
    OI = np.array([r[2] for r in rows])
    IV = np.array([r[3] for r in rows])
    G = np.array([r[4] for r in rows])
    T = np.array([r[5] for r in rows])
    gex_now = sign * G * OI * 100 * spot * spot * 0.01
    total = float(gex_now.sum())
    # by strike, within +-8% of spot
    near = np.abs(K / spot - 1) <= 0.08
    by = {}
    for k_, v_, s_ in zip(K[near], gex_now[near], sign[near]):
        b = by.setdefault(float(k_), [0.0, 0.0])
        b[0 if s_ > 0 else 1] += float(v_)
    strikes = sorted(by)
    call_wall = max(strikes, key=lambda x: by[x][0]) if strikes else None
    put_wall = min(strikes, key=lambda x: by[x][1]) if strikes else None
    # profile: recompute gamma at other spot levels with Black-Scholes (r = 0)
    ok = (IV > 0.01) & (IV < 5)
    levels = np.linspace(spot * 0.9, spot * 1.1, 81)
    prof = []
    for s in levels:
        sq = IV[ok] * np.sqrt(T[ok])
        d1 = (np.log(s / K[ok]) + 0.5 * IV[ok] ** 2 * T[ok]) / sq
        gam = _norm_pdf(d1) / (s * sq)
        prof.append(float((sign[ok] * gam * OI[ok] * 100 * s * s * 0.01).sum()))
    flip = None
    for i in range(1, len(levels)):
        a, b = prof[i - 1], prof[i]
        if a == 0 or (a < 0) != (b < 0):
            x = levels[i - 1] + (levels[i] - levels[i - 1]) * (0 - a) / (b - a) if b != a else levels[i]
            if flip is None or abs(x - spot) < abs(flip - spot):
                flip = float(x)
    # max pain, next monthly (AM) expiry
    mp = None
    monthly = sorted({r[6] for r in rows if r[7]})
    if monthly:
        e = monthly[0]
        sel = [r for r in rows if r[6] == e]
        ks = sorted({r[0] for r in sel})
        if ks:
            def pain(s):
                return sum(r[2] * (max(0, s - r[0]) if r[1] > 0 else max(0, r[0] - s)) for r in sel)
            mp = {"expiry": e, "strike": min(ks, key=pain)}
    # bucket strikes for the chart (about 40 bars)
    step = _nice_step(spot * 0.16 / 40)
    buckets = {}
    for k_ in strikes:
        bk = round(k_ / step) * step
        b = buckets.setdefault(bk, [0.0, 0.0])
        b[0] += by[k_][0]
        b[1] += by[k_][1]
    return {
        "label": label, "spot": spot, "time": chain.get("timestamp"),
        "total": total, "flip": flip, "call_wall": call_wall, "put_wall": put_wall,
        "regime": "positive" if total > 0 else "negative",
        "pc_volume": round(put_vol / call_vol, 3) if call_vol else None,
        "pc_oi": round(put_oi / call_oi, 3) if call_oi else None,
        "zero_dte_share": round(vol_0dte / vol_total, 3) if vol_total else None,
        "max_pain": mp,
        "profile": {"x": [round(float(x), 2) for x in levels], "y": [round(y / 1e9, 4) for y in prof]},
        "strikes": [[k, round(v[0] / 1e9, 4), round(v[1] / 1e9, 4)] for k, v in sorted(buckets.items())],
        "note": "Model estimate from Cboe delayed data (15 min). Assumes dealers are long calls and short puts.",
    }


def _nice_step(x):
    for s in (1, 2, 2.5, 5, 10, 25, 50, 100, 250, 500):
        if s >= x:
            return s
    return 1000


# ------------------------------------------------------------------ assemble
def build(prev: dict | None, need_history: bool, now_et: datetime, do_gex: bool):
    prev = prev or {}
    prev_hist = (prev.get("_hist") or {})
    hist = dict(prev_hist)
    items = {}
    from concurrent.futures import ThreadPoolExecutor

    def fetch(key):
        h = fetch_history(key) if (need_history or key not in hist) else None
        return key, h, fetch_quote(key)
    with ThreadPoolExecutor(max_workers=6) as ex:
        got = list(ex.map(fetch, list(UNIVERSE)))
    fetched = {k: (h, q) for k, h, q in got}
    for key in UNIVERSE:
        h, q = fetched[key]
        if h:
            hist[key] = h
        if not q and key in (prev.get("items") or {}):
            q = dict(prev["items"][key].get("q") or {})
            if q:
                q["stale"] = True
        tech = technicals(hist.get(key), q, now_et.date())
        it = {k: UNIVERSE[key][k] for k in ("label", "group", "unit")}
        if q:
            chg = (q["price"] - q["prev"]) if q.get("prev") else None
            it["q"] = q
            it["chg"] = chg
            it["pct"] = (chg / q["prev"]) if (chg is not None and q["prev"]) else None
        it["t"] = tech
        if hist.get(key):
            hc, hd = list(hist[key]["c"]), list(hist[key]["d"])
            if q and q.get("price") is not None and q.get("time"):
                qd = datetime.fromtimestamp(q["time"], src.ET).date().isoformat()
                if hd and qd > hd[-1]:
                    hd.append(qd)
                    hc.append(q["price"])
                elif hd and qd == hd[-1]:
                    hc[-1] = q["price"]
            if key in TECH:
                # 6 months of closes with 50- and 200-day averages for the technicals charts
                n = 130
                m50 = [sum(hc[i - 49:i + 1]) / 50 if i >= 49 else None for i in range(len(hc))]
                m200 = [sum(hc[i - 199:i + 1]) / 200 if i >= 199 else None for i in range(len(hc))]
                it["h"] = {"d": hd[-n:], "c": [round(x, 4) for x in hc[-n:]],
                           "m50": [round(x, 4) if x else None for x in m50[-n:]],
                           "m200": [round(x, 4) if x else None for x in m200[-n:]]}
            else:
                it["h"] = {"d": hd[-30:], "c": [round(x, 4) for x in hc[-30:]]}
        items[key] = it
    out = {"updated": int(now_et.timestamp()), "items": items, "sectors": [s[0] for s in SECTORS]}
    # volatility curve
    curve = []
    for k, days in (("VIX9D", 9), ("VIX", 30), ("VIX3M", 93), ("VIX6M", 186), ("VIX1Y", 365)):
        p = ((items.get(k) or {}).get("q") or {}).get("price")
        if p:
            curve.append({"k": k, "days": days, "v": p})
    vix = next((c["v"] for c in curve if c["k"] == "VIX"), None)
    v3 = next((c["v"] for c in curve if c["k"] == "VIX3M"), None)
    out["vol"] = {"curve": curve, "vix_vix3m": round(vix / v3, 3) if vix and v3 else None,
                  "shape": ("backwardation" if vix and v3 and vix > v3 else "contango") if vix and v3 else None}
    spx = items.get("SPX", {})
    if vix and spx.get("q"):
        em = vix / 15.87 / 100
        ref = ((items.get("ES") or {}).get("q") or {}).get("price") if now_et.hour < 10 else spx["q"]["price"]
        ref = ref or spx["q"]["price"]
        out["vol"]["expected_move"] = {"pct": round(em * 100, 2), "pts": round(ref * em, 1),
                                       "lo": round(ref * (1 - em), 1), "hi": round(ref * (1 + em), 1),
                                       "ref": round(ref, 2)}
        rv = (spx.get("t") or {}).get("rv20")
        if rv:
            out["vol"]["vrp"] = round(vix - rv, 2)
    # dealer gamma
    gex = dict(prev.get("gex") or {})
    if do_gex:
        for sym, label in (("_SPX", "SPX"), ("QQQ", "QQQ")):
            if src.time_left() < 120:
                break
            try:
                g = compute_gex(src.cboe_options(sym), label)
            except Exception as e:  # a bad chain must not stop the build
                src.note("gex", False, f"{label}: {type(e).__name__} {e}")
                g = None
            if g:
                gex[label] = g
    out["gex"] = gex
    out["_hist"] = hist
    return out
