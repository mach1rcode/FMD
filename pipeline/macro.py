"""Yield curve, Fed path and FRED macro series."""
from __future__ import annotations

from datetime import date, timedelta

import sources as src

# id, label, group, transform, unit, frequency
FRED = [
    ("CPIAUCNS", "CPI (y/y)", "Inflation", "yoy", "%", "m"),
    ("CPILFENS", "Core CPI (y/y)", "Inflation", "yoy", "%", "m"),
    ("CPIAUCSL", "CPI (m/m)", "Inflation", "mom", "%", "m"),
    ("CPILFESL", "Core CPI (m/m)", "Inflation", "mom", "%", "m"),
    ("PCEPI", "PCE prices (y/y)", "Inflation", "yoy", "%", "m"),
    ("PCEPILFE", "Core PCE (y/y)", "Inflation", "yoy", "%", "m"),
    ("T10YIE", "10-yr breakeven", "Inflation", "level", "%", "d"),
    ("PAYEMS", "Payrolls (monthly change)", "Labor", "diff", "k", "m"),
    ("UNRATE", "Unemployment rate", "Labor", "level", "%", "m"),
    ("ICSA", "Initial jobless claims", "Labor", "level", "k", "w"),
    ("JTSJOL", "Job openings (JOLTS)", "Labor", "level", "k", "m"),
    ("CES0500000003", "Avg hourly earnings", "Labor", "yoy", "%", "m"),
    ("SAHMREALTIME", "Sahm rule", "Labor", "level", "pts", "m"),
    ("A191RL1Q225SBEA", "Real GDP (q/q, annual rate)", "Growth", "level", "%", "q"),
    ("RSAFS", "Retail sales (m/m)", "Growth", "mom", "%", "m"),
    ("INDPRO", "Industrial production (y/y)", "Growth", "yoy", "%", "m"),
    ("UMCSENT", "Consumer sentiment (UMich)", "Growth", "level", "", "m"),
    ("BAMLH0A0HYM2", "High-yield spread (OAS)", "Credit & liquidity", "level", "bp", "d"),
    ("BAMLC0A0CM", "IG corporate spread (OAS)", "Credit & liquidity", "level", "bp", "d"),
    ("NFCI", "Chicago Fed financial conditions", "Credit & liquidity", "level", "", "w"),
    ("WALCL", "Fed balance sheet", "Credit & liquidity", "level", "$T", "w"),
    ("RRPONTSYD", "Reverse repo (ON RRP)", "Credit & liquidity", "level", "$B", "d"),
    ("WTREGEN", "Treasury General Account", "Credit & liquidity", "level", "$B", "w"),
    ("MORTGAGE30US", "30-yr mortgage rate", "Credit & liquidity", "level", "%", "w"),
    ("DTWEXBGS", "Broad dollar index", "Credit & liquidity", "level", "", "d"),
]
FED = [("DFEDTARL", "lower"), ("DFEDTARU", "upper"), ("DFF", "effective"), ("IORB", "iorb"), ("SOFR", "sofr")]
SEP = [("FEDTARMD", "median"), ("FEDTARMDLR", "longer_run")]
CURVE_FRED = [("DGS1MO", "1M"), ("DGS3MO", "3M"), ("DGS6MO", "6M"), ("DGS1", "1Y"), ("DGS2", "2Y"),
              ("DGS3", "3Y"), ("DGS5", "5Y"), ("DGS7", "7Y"), ("DGS10", "10Y"), ("DGS20", "20Y"), ("DGS30", "30Y")]
TENOR_YEARS = {"1M": 1 / 12, "6W": 0.125, "2M": 1 / 6, "3M": .25, "4M": 1 / 3, "6M": .5, "1Y": 1, "2Y": 2, "3Y": 3,
               "5Y": 5, "7Y": 7, "10Y": 10, "20Y": 20, "30Y": 30}


def _transform(rows, how, sid):
    if not rows:
        return []
    d = [r[0] for r in rows]
    v = [r[1] for r in rows]
    if how == "level":
        out = list(zip(d, v))
    elif how == "diff":
        out = [(d[i], v[i] - v[i - 1]) for i in range(1, len(v))]
    elif how == "mom":
        out = [(d[i], (v[i] / v[i - 1] - 1) * 100) for i in range(1, len(v)) if v[i - 1]]
    elif how == "yoy":
        idx = {x: y for x, y in zip(d, v)}
        out = []
        for x, y in zip(d, v):
            prior = f"{int(x[:4]) - 1}{x[4:]}"
            if prior in idx and idx[prior]:
                out.append((x, (y / idx[prior] - 1) * 100))
    else:
        out = list(zip(d, v))
    if sid in ("BAMLH0A0HYM2", "BAMLC0A0CM"):
        out = [(a, b * 100) for a, b in out]          # % -> bp
    if sid == "WALCL":
        out = [(a, b / 1e6) for a, b in out]          # $mn -> $T
    if sid == "WTREGEN":
        out = [(a, b / 1e3) for a, b in out]          # $mn -> $B
    if sid == "ICSA":
        out = [(a, b / 1e3) for a, b in out]
    return out


def _thin(rows, n):
    if len(rows) <= n:
        return rows
    step = len(rows) / n
    pick = [rows[int(i * step)] for i in range(n)]
    if pick[-1] != rows[-1]:
        pick[-1] = rows[-1]
    return pick


def build_macro(prev: dict | None):
    prev = prev or {}
    old = {s["id"]: s for s in prev.get("series", [])}
    series = []
    start = (date.today() - timedelta(days=365 * 6)).isoformat()
    for sid, label, group, how, unit, freq in FRED:
        rows = src.fred_series(sid, start)
        if not rows:
            if sid in old:
                o = dict(old[sid])
                o["stale"] = True
                series.append(o)
            continue
        tr = _transform(rows, how, sid)
        if not tr:
            continue
        last, prior = tr[-1], (tr[-2] if len(tr) > 1 else None)
        hist = tr[-60:] if freq in ("m", "q") else _thin(tr[-520:], 120)
        series.append({"id": sid, "label": label, "group": group, "unit": unit, "freq": freq, "how": how,
                       "date": last[0], "value": round(last[1], 4),
                       "prior": round(prior[1], 4) if prior else None,
                       "h": [[a, round(b, 4)] for a, b in hist]})
    return {"series": series}


def build_rates(prev: dict | None, today: date):
    prev = prev or {}
    curve = {}
    for y in (today.year - 1, today.year):
        rows = src.treasury_curve_year(y)
        if rows:
            curve.update(rows)
    source = "U.S. Treasury"
    if len(curve) < 30:
        # fallback: FRED constant-maturity series
        start = (today - timedelta(days=760)).isoformat()
        cols = {}
        for sid, short in CURVE_FRED:
            rows = src.fred_series(sid, start)
            for d, v in rows or []:
                cols.setdefault(d, {})[short] = v
        if len(cols) > 30:
            curve, source = cols, "FRED"
    if not curve and prev.get("curve"):
        out = dict(prev)
        out["stale"] = True
        return out
    days = sorted(curve)
    out = {"source": source}
    if days:
        last = days[-1]

        def at(delta_days):
            target = (date.fromisoformat(last) - timedelta(days=delta_days)).isoformat()
            older = [d for d in days if d <= target]
            return older[-1] if older else None

        snaps = []
        for lab, dd in (("Latest", 0), ("1 week ago", 7), ("1 month ago", 30), ("1 year ago", 365)):
            d = at(dd) if dd else last
            if d:
                pts = [{"t": k, "y": TENOR_YEARS[k], "v": v} for k, v in curve[d].items() if v is not None]
                pts.sort(key=lambda p: p["y"])
                snaps.append({"label": lab, "date": d, "pts": pts})
        out["curve"] = snaps
        spreads = {"2s10s": [], "3m10y": [], "5s30s": [], "2y": [], "10y": []}
        for d in days[-520:]:
            r = curve[d]
            if r.get("2Y") is not None and r.get("10Y") is not None:
                spreads["2s10s"].append([d, round((r["10Y"] - r["2Y"]) * 100, 1)])
            if r.get("3M") is not None and r.get("10Y") is not None:
                spreads["3m10y"].append([d, round((r["10Y"] - r["3M"]) * 100, 1)])
            if r.get("5Y") is not None and r.get("30Y") is not None:
                spreads["5s30s"].append([d, round((r["30Y"] - r["5Y"]) * 100, 1)])
            if r.get("2Y") is not None:
                spreads["2y"].append([d, r["2Y"]])
            if r.get("10Y") is not None:
                spreads["10y"].append([d, r["10Y"]])
        out["spreads"] = {k: _thin(v, 260) for k, v in spreads.items()}
    # Fed
    fed = {}
    start = (today - timedelta(days=800)).isoformat()
    for sid, key in FED:
        rows = src.fred_series(sid, start)
        if rows:
            fed[key] = rows[-1][1]
            fed[key + "_date"] = rows[-1][0]
            if key == "effective":
                fed["effective_h"] = _thin([[a, b] for a, b in rows], 160)
    sep = {}
    for sid, key in SEP:
        rows = src.fred_series(sid, "2020-01-01")
        if rows:
            sep[key] = [[a[:4], b] for a, b in rows if a[:4] >= str(today.year)] if key == "median" else rows[-1][1]
    if sep:
        fed["sep"] = sep
    if not fed and prev.get("fed"):
        fed = prev["fed"]
    if fed.get("lower") is not None and fed.get("upper") is not None:
        mid = (fed["lower"] + fed["upper"]) / 2
        two = ((out.get("spreads") or {}).get("2y") or [[None, None]])[-1][1]
        if two is not None:
            fed["two_minus_mid_bp"] = round((two - mid) * 100, 1)
            fed["two_year"] = two
    out["fed"] = fed
    return out
