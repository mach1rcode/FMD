"""S&P 500 breadth from daily closes of each member (universe and sectors from Sift)."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta

import numpy as np

import sources as src


def universe(settings):
    base = settings.get("sift_data", "")
    cons = src.sift_csv(base, "sp500_constituents.csv") or []
    screen = src.sift_csv(base, "screen.csv") or []
    caps = {r["ticker"]: src.fnum(r.get("market_cap")) for r in screen if r.get("ticker")}
    members = [{"t": r["ticker"], "n": r.get("name", ""), "s": r.get("sector", "")} for r in cons if r.get("ticker")]
    return members, caps


def _merge(old, new):
    if not old:
        return new
    m = dict(zip(old["d"], old["c"]))
    m.update(zip(new["d"], new["c"]))
    d = sorted(m)[-520:]
    return {"d": d, "c": [m[x] for x in d]}


def refresh_history(members, hist: dict, budget_s: float = 420):
    """Update daily closes for each member. Stale names first; stops at the time budget."""
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time()
    cutoff = (date.today() - timedelta(days=12)).isoformat()
    order = sorted(members, key=lambda m: (hist.get(m["t"]) or {"d": [""]})["d"][-1])

    def one(m):
        if time.time() - t0 > budget_s or src.time_left() < 60:
            return m["t"], None, None
        t = m["t"]
        old = hist.get(t)
        rng = "1mo" if old and old["d"] and old["d"][-1] >= cutoff and len(old["d"]) > 300 else "2y"
        rows, _ = src.yahoo_daily(t.replace(".", "-"), rng)
        if not rows:
            rows = src.cboe_daily(t)
            if rows and rng == "1mo":
                rows = rows[-25:]
        if not rows:
            rows = src.nasdaq_hist(t.replace(".", "/") if "." not in t else t.replace(".", "-"), "stocks", 40 if rng == "1mo" else 760)
        return t, rows, old
    got = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        for t, rows, old in ex.map(one, order):
            if rows:
                hist[t] = _merge(old, {"d": [r[0] for r in rows], "c": [r[1] for r in rows]})
                got += 1
    return got


def ema(series, n):
    k = 2 / (n + 1)
    out, e = [], None
    for x in series:
        e = x if e is None else e + k * (x - e)
        out.append(e)
    return out


def _roll(M, win, minfrac=0.9):
    """Rolling mean along axis 1 with NaNs; NaN where too few values."""
    V = np.nan_to_num(M)
    C = (~np.isnan(M)).astype(float)
    cs = np.cumsum(np.pad(V, ((0, 0), (1, 0))), axis=1)
    cc = np.cumsum(np.pad(C, ((0, 0), (1, 0))), axis=1)
    out = np.full(M.shape, np.nan)
    if M.shape[1] >= win:
        s = cs[:, win:] - cs[:, :-win]
        c = cc[:, win:] - cc[:, :-win]
        with np.errstate(invalid="ignore", divide="ignore"):
            m = np.where(c >= win * minfrac, s / np.maximum(c, 1), np.nan)
        out[:, win - 1:] = m
    return out


def _rollmax(M, win, fn, start=0):
    out = np.full(M.shape, np.nan)
    for j in range(max(win - 1, start), M.shape[1]):
        w = M[:, j - win + 1:j + 1]
        ok = (~np.isnan(w)).sum(axis=1) > 200
        with np.errstate(all="ignore"):
            r = fn(w, axis=1)
        out[:, j] = np.where(ok, r, np.nan)
    return out


def compute(members, hist: dict, caps: dict):
    if not hist:
        return None
    counts = {}
    for t, h in hist.items():
        for d in h["d"]:
            counts[d] = counts.get(d, 0) + 1
    n = len(hist)
    days = sorted(d for d, c in counts.items() if c >= 0.8 * n)[-520:]
    if len(days) < 30:
        return None
    sector_of = {m["t"]: m["s"] for m in members}
    name_of = {m["t"]: m["n"] for m in members}
    tick = sorted(hist)
    M = np.full((len(tick), len(days)), np.nan)
    di = {d: j for j, d in enumerate(days)}
    for i, t in enumerate(tick):
        for d, c in zip(hist[t]["d"], hist[t]["c"]):
            j = di.get(d)
            if j is not None and c is not None:
                M[i, j] = c
    prev = np.roll(M, 1, axis=1)
    prev[:, 0] = np.nan
    with np.errstate(invalid="ignore"):
        adv = np.nansum(M > prev, axis=0)
        dec = np.nansum(M < prev, axis=0)
    ma = {w: _roll(M, w) for w in (20, 50, 200)}
    k0 = max(1, len(days) - 260)
    hi = _rollmax(M, 252, np.nanmax, k0) if len(days) >= 252 else None
    lo = _rollmax(M, 252, np.nanmin, k0) if len(days) >= 252 else None
    hist_rows = []
    for j in range(k0, len(days)):
        row = {"d": days[j], "adv": int(adv[j]), "dec": int(dec[j])}
        x = M[:, j]
        for w in (20, 50, 200):
            m = ma[w][:, j]
            ok = ~np.isnan(m) & ~np.isnan(x)
            row["p%d" % w] = round(float((x[ok] > m[ok]).mean() * 100), 1) if ok.sum() > 50 else None
        if hi is not None:
            okh = ~np.isnan(hi[:, j]) & ~np.isnan(x)
            row["nh"] = int((x[okh] >= hi[okh, j]).sum())
            row["nl"] = int((x[okh] <= lo[okh, j]).sum())
        else:
            row["nh"] = row["nl"] = None
        hist_rows.append(row)
    adv_hist, dec_hist = list(adv[1:]), list(dec[1:])
    net = [a - d for a, d in zip(adv_hist, dec_hist)]
    mco = [a - b for a, b in zip(ema(net, 19), ema(net, 39))]
    ratio = [a / (a + d) if (a + d) else 0.5 for a, d in zip(adv_hist, dec_hist)]
    zbt = ema(ratio, 10)
    off = len(adv_hist) - len(hist_rows)
    for j, r in enumerate(hist_rows):
        r["mco"] = round(float(mco[off + j]), 1)
        r["zbt"] = round(float(zbt[off + j]), 3)
    series = {t: [None if np.isnan(v) else float(v) for v in M[i, -60:]] for i, t in enumerate(tick)}
    last = hist_rows[-1]
    # ZBT: setup below 0.40, signal above 0.615 within 10 sessions
    zrecent = [r["zbt"] for r in hist_rows[-11:]]
    zbt_status = "THRUST" if (min(zrecent[:-1] or [1]) < 0.40 and zrecent[-1] > 0.615) else \
        "setup (below 0.40)" if zrecent[-1] < 0.40 else "no signal"
    # sectors
    sect = {}
    movers = []
    for t, c in series.items():
        x, y = c[-1], c[-2]
        w = [v for v in c[-50:] if v is not None]
        s = sector_of.get(t, "Other")
        e = sect.setdefault(s, [0, 0, 0.0, 0])
        if x is not None and len(w) >= 45:
            e[1] += 1
            e[0] += x > sum(w) / len(w)
        if x is not None and y:
            e[2] += x / y - 1
            e[3] += 1
            movers.append((x / y - 1, t))
    sectors = [{"sector": s, "p50": round(v[0] / v[1] * 100, 1) if v[1] else None,
                "avg_ret": round(v[2] / v[3] * 100, 2) if v[3] else None, "n": v[1]} for s, v in sect.items()]
    sectors.sort(key=lambda x: -(x["p50"] or 0))
    movers.sort()
    ew = sum(r for r, _ in movers) / len(movers) if movers else None
    cap_w = None
    tot_cap = sum(caps.get(t) or 0 for _, t in movers)
    if tot_cap:
        cap_w = sum(r * (caps.get(t) or 0) for r, t in movers) / tot_cap
    fmt = lambda lst: [{"t": t, "n": name_of.get(t, ""), "r": round(r * 100, 2)} for r, t in lst]
    return {
        "date": last["d"], "members": len(series), "adv": last["adv"], "dec": last["dec"],
        "p20": last["p20"], "p50": last["p50"], "p200": last["p200"], "nh": last["nh"], "nl": last["nl"],
        "mco": last["mco"], "zbt": last["zbt"], "zbt_status": zbt_status,
        "ew_ret": round(ew * 100, 2) if ew is not None else None,
        "cw_ret": round(cap_w * 100, 2) if cap_w is not None else None,
        "sectors": sectors, "up": fmt(movers[::-1][:6]), "down": fmt(movers[:6]),
        "h": hist_rows,
        "note": "Calculated from daily closes of S&P 500 members (list from Sift). The Zweig thrust here uses "
                "S&P 500 members, not all NYSE issues, so it differs from the brief's NYSE reading.",
    }


def snapshot(members, caps, prev_hist_rows, budget_s=360):
    """Breadth from one quote per member (Yahoo via the PDG worker): above 50/200-day averages,
    52-week highs and lows, advancers and decliners. Used when daily closes are not available.
    Each day's snapshot is kept, so the history grows over time."""
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time()

    def one(m):
        if time.time() - t0 > budget_s or src.time_left() < 60:
            return m, None
        return m, src.pdg_quote(m["t"].replace(".", "-"))
    with ThreadPoolExecutor(max_workers=2) as ex:
        got = [(m, q) for m, q in ex.map(one, members) if q]
    if len(got) < 0.6 * len(members):
        return None
    adv = sum(1 for _, q in got if q.get("prev") and q["price"] > q["prev"])
    dec = sum(1 for _, q in got if q.get("prev") and q["price"] < q["prev"])
    a50 = [q["price"] > q["ma50"] for _, q in got if q.get("ma50")]
    a200 = [q["price"] > q["ma200"] for _, q in got if q.get("ma200")]
    nh = sum(1 for _, q in got if q.get("hi52") and q["price"] >= q["hi52"] * 0.999)
    nl = sum(1 for _, q in got if q.get("lo52") and q["price"] <= q["lo52"] * 1.001)
    day = max((datetime.fromtimestamp(q["time"], src.ET).date().isoformat() for _, q in got if q.get("time")), default=date.today().isoformat())
    sect, movers = {}, []
    for m, q in got:
        e = sect.setdefault(m["s"], [0, 0, 0.0, 0])
        if q.get("ma50"):
            e[1] += 1
            e[0] += q["price"] > q["ma50"]
        if q.get("prev"):
            r = q["price"] / q["prev"] - 1
            e[2] += r
            e[3] += 1
            movers.append((r, m["t"], m["n"]))
    movers.sort()
    rows = [r for r in (prev_hist_rows or []) if r["d"] != day]
    row = {"d": day, "adv": adv, "dec": dec, "p50": round(sum(a50) / len(a50) * 100, 1) if a50 else None,
           "p200": round(sum(a200) / len(a200) * 100, 1) if a200 else None, "p20": None, "nh": nh, "nl": nl}
    rows = (rows + [row])[-260:]
    net = [r["adv"] - r["dec"] for r in rows]
    mco = [a - b for a, b in zip(ema(net, 19), ema(net, 39))]
    ratio = [r["adv"] / (r["adv"] + r["dec"]) if (r["adv"] + r["dec"]) else 0.5 for r in rows]
    zbt = ema(ratio, 10)
    for j, r in enumerate(rows):
        r["mco"] = round(mco[j], 1) if len(rows) >= 20 else None
        r["zbt"] = round(zbt[j], 3) if len(rows) >= 10 else None
    tot_cap = sum(caps.get(t) or 0 for _, t, _ in movers)
    fmt = lambda lst: [{"t": t, "n": n, "r": round(r * 100, 2)} for r, t, n in lst]
    zr = [r["zbt"] for r in rows[-11:] if r["zbt"] is not None]
    return {
        "date": day, "members": len(got), "adv": adv, "dec": dec, "p20": None, "p50": row["p50"], "p200": row["p200"],
        "nh": nh, "nl": nl, "mco": rows[-1]["mco"], "zbt": rows[-1]["zbt"],
        "zbt_status": ("THRUST" if len(zr) > 1 and min(zr[:-1]) < 0.40 and zr[-1] > 0.615 else
                       "setup (below 0.40)" if zr and zr[-1] < 0.40 else "no signal") if zr else "building history",
        "ew_ret": round(sum(r for r, _, _ in movers) / len(movers) * 100, 2) if movers else None,
        "cw_ret": round(sum(r * (caps.get(t) or 0) for r, t, _ in movers) / tot_cap * 100, 2) if tot_cap else None,
        "sectors": sorted([{"sector": k, "p50": round(v[0] / v[1] * 100, 1) if v[1] else None,
                            "avg_ret": round(v[2] / v[3] * 100, 2) if v[3] else None, "n": v[1]} for k, v in sect.items()],
                          key=lambda x: -(x["p50"] or 0)),
        "up": fmt(movers[::-1][:6]), "down": fmt(movers[:6]), "h": rows, "mode": "snapshot",
        "note": "Snapshot mode: one Yahoo quote per S&P 500 member (50/200-day averages and 52-week range as Yahoo "
                "reports them). The history, McClellan oscillator and Zweig thrust build up one day at a time. "
                "S&P 500 members only, so readings differ from NYSE-wide figures.",
    }
