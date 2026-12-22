"""Option search support: a quantitative pre-earnings scan, the daily option search files,
a tracker that prices every flagged idea from the Cboe delayed option chain, and a paper record
of every structure the scan tests.

Scan rules (v3, Dec 2026; builds on the saved "option search" v2):
  - earnings in the next 16 days, liquid names
  - event-only implied move: the ATM straddle less the normal-day variance (from the term structure),
    compared with the stock's past report moves
  - market odds: the risk-neutral distribution read from the strike chain (Breeden-Litzenberger)
  - the stock's own record (past report moves, valued at the exit-day close with IV back at its base level)
    is blended with the market odds: p = (n * p_hist + k * p_mkt) / (n + k). The market is the base rate.
  - EV is the full payoff average at fill prices (buy at the ask, sell at the bid), with exit cost and fees
  - fractional Kelly size from the same blended outcomes
  - direction factor (trend), flow as a tiebreaker; calls, puts, and call/put spreads
  - every structure the scan tests goes to a paper record. It is settled at the exit-day close,
    so the model's probabilities can be graded (Brier score, calibration buckets) against the market's
"""
from __future__ import annotations

import bisect
import json
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import sources as src

ROOT = Path(__file__).resolve().parent.parent
OPT_RE = re.compile(r"^([A-Z.]+?)(\d{6})([CP])(\d{8})$")

RULES = "v3"   # stamped on scan rows and paper trades, so results can be split by rule version
DEFAULTS = {
    "shrink_k": 5.0,           # weight of the market odds, in reports: p = (n*p_hist + k*p_mkt) / (n + k)
    "fee_per_contract": 0.65,  # commission per contract, each way
    "kelly_fraction": 0.5,     # share of full Kelly to show as the size
    "max_cost_pct": 0.20,      # round-trip cost (spread + fees) above this share of the mid = "wide"
}
PAPER_KEEP = 4000


def conf(settings=None):
    c = dict(DEFAULTS)
    for k, v in (((settings or {}).get("options")) or {}).items():
        if k in c and isinstance(v, (int, float)) and not isinstance(v, bool):
            c[k] = float(v)
    return c


# ------------------------------------------------------------------ Black-Scholes (zero rates)
SQ2 = math.sqrt(2.0)


def ncdf(x):
    return 0.5 * (1.0 + math.erf(x / SQ2))


def npdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def bs(s, k, t, iv, cp):
    """Option value with zero rates; t in years. No time or no vol -> intrinsic value."""
    intr = max(0.0, s - k) if cp == "C" else max(0.0, k - s)
    if t <= 0 or not iv or iv <= 0 or s <= 0 or k <= 0:
        return intr
    v = iv * math.sqrt(t)
    d1 = (math.log(s / k) + 0.5 * v * v) / v
    d2 = d1 - v
    return s * ncdf(d1) - k * ncdf(d2) if cp == "C" else k * ncdf(-d2) - s * ncdf(-d1)


def bs_greeks(s, k, t, iv, cp):
    """Delta, gamma, theta per calendar day, vega per 1 vol point. Per share."""
    if t <= 0 or not iv or iv <= 0 or s <= 0 or k <= 0:
        itm = s > k if cp == "C" else s < k
        return {"delta": (1.0 if itm else 0.0) * (1 if cp == "C" else -1), "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    v = iv * math.sqrt(t)
    d1 = (math.log(s / k) + 0.5 * v * v) / v
    pdf = npdf(d1)
    return {"delta": ncdf(d1) if cp == "C" else ncdf(d1) - 1, "gamma": pdf / (s * v),
            "theta": -s * pdf * iv / (2 * math.sqrt(t)) / 365, "vega": s * pdf * math.sqrt(t) / 100}


# ------------------------------------------------------------------ chain helpers
def parse_chain(chain):
    data = (chain or {}).get("data") or {}
    spot = src.fnum(data.get("current_price")) or src.fnum(data.get("close"))
    rows = {}
    for o in data.get("options") or []:
        m = OPT_RE.match(o.get("option") or "")
        if not m:
            continue
        _, ymd, cp, k = m.groups()
        exp = date(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:6]))
        bid, ask = src.fnum(o.get("bid")) or 0, src.fnum(o.get("ask")) or 0
        last = src.fnum(o.get("last_trade_price")) or 0
        mid = (bid + ask) / 2 if bid > 0 and ask > 0 else (ask if ask > 0 and last == 0 else last)
        rows[o["option"]] = {"exp": exp, "cp": cp, "k": int(k) / 1000, "bid": bid, "ask": ask, "mid": mid,
                             "iv": src.fnum(o.get("iv")), "oi": src.fnum(o.get("open_interest")) or 0,
                             "vol": src.fnum(o.get("volume")) or 0, "delta": src.fnum(o.get("delta"))}
    return spot, rows


def occ(root: str, exp: str, cp: str, strike: float) -> str:
    d = date.fromisoformat(exp)
    return f"{root.replace('.', '')}{d.strftime('%y%m%d')}{cp}{int(round(strike * 1000)):08d}"


def leg(rows, exp, cp, k):
    for r in rows.values():
        if r["exp"] == exp and r["cp"] == cp and abs(r["k"] - k) < 1e-6:
            return r
    return None


def atm_iv(spot, t, c, p):
    ivs = [o["iv"] for o in (c, p) if o and o.get("iv") and 0.01 < o["iv"] < 10]
    if ivs:
        return sum(ivs) / len(ivs)
    if c and p and c["mid"] > 0 and p["mid"] > 0 and t > 0:   # invert the straddle: S*sigma*sqrt(T)*0.798
        return (c["mid"] + p["mid"]) / (math.sqrt(2 / math.pi) * spot * math.sqrt(t))
    return None


# ------------------------------------------------------------------ market distribution (primer page 01)
def _pava_dec(y):
    """Least-squares fit that does not increase (pool adjacent violators)."""
    blocks = []
    for v in y:
        blocks.append([v, 1.0, 1])
        while len(blocks) > 1 and blocks[-2][0] < blocks[-1][0]:
            v2, w2, c2 = blocks.pop()
            v1, w1, c1 = blocks.pop()
            blocks.append([(v1 * w1 + v2 * w2) / (w1 + w2), w1 + w2, c1 + c2])
    out = []
    for v, _, c in blocks:
        out += [v] * c
    return out


def market_dist(rows, exp, spot):
    """Risk-neutral distribution of the price at expiry, read from the strike chain.
    Call value at each strike from out-of-the-money mids (put-call parity below spot, zero rates).
    P(S > K) between two strikes = -(C2 - C1) / (K2 - K1), fitted to stay in [0, 1] and not increase.
    Tails: uniform, with the mean that the price at the end strike implies.
    Returns {"x": points, "m": masses, "mids", "g": P(S > mid), "lo": [a, b], "hi": [a, b]} or None."""
    by_k = {}
    for r in rows.values():
        if r["exp"] == exp:
            by_k.setdefault(r["k"], {})[r["cp"]] = r
    ks, cs = [], []
    for k in sorted(by_k):
        c, p = by_k[k].get("C"), by_k[k].get("P")
        cm = c["mid"] if c and c["mid"] > 0 and c["bid"] > 0 else None
        pm = p["mid"] if p and p["mid"] > 0 and p["bid"] > 0 else None
        if k >= spot:
            v = cm if cm is not None else (pm + spot - k if pm is not None else None)
        else:
            v = pm + spot - k if pm is not None else cm
        if v is not None:
            ks.append(k)
            cs.append(max(v, 0.0))
    if len(ks) < 5:
        return None
    mids, g = [], []
    for i in range(len(ks) - 1):
        mids.append((ks[i] + ks[i + 1]) / 2)
        g.append((cs[i] - cs[i + 1]) / (ks[i + 1] - ks[i]))
    g = [min(1.0, max(0.0, v)) for v in _pava_dec(g)]
    x, m = [], []
    lo_m, hi_m = 1 - g[0], g[-1]
    lo, hi = None, None
    if lo_m > 1e-9:
        put0 = max(cs[0] - spot + ks[0], 0.0)            # put at the lowest strike, by parity
        xl = max(ks[0] - put0 / lo_m, 0.3 * ks[0])      # mean of S below the lowest strike
        x.append(xl)
        m.append(lo_m)
        lo = [max(2 * xl - mids[0], 0.0), mids[0]]
    for i in range(1, len(ks) - 1):
        mi = g[i - 1] - g[i]
        if mi > 1e-12:
            x.append(ks[i])
            m.append(mi)
    if hi_m > 1e-9:
        xh = ks[-1] + cs[-1] / hi_m                      # mean of S above the highest strike
        x.append(xh)
        m.append(hi_m)
        hi = [mids[-1], max(2 * xh - mids[-1], mids[-1] + 1e-6)]
    tot = sum(m)
    return {"x": x, "m": [v / tot for v in m], "mids": mids, "g": g, "lo": lo, "hi": hi}


def p_above(dist, s):
    """Market probability that the price at expiry is above s."""
    mids, g = dist["mids"], dist["g"]
    if s <= mids[0]:
        lo = dist.get("lo")
        if not lo or s <= lo[0]:
            return 1.0
        return g[0] + (1 - g[0]) * (mids[0] - s) / (mids[0] - lo[0])
    if s >= mids[-1]:
        hi = dist.get("hi")
        if not hi or s >= hi[1]:
            return 0.0
        return g[-1] * (hi[1] - s) / (hi[1] - mids[-1])
    i = bisect.bisect_right(mids, s)
    a, b = mids[i - 1], mids[i]
    return g[i - 1] + (g[i] - g[i - 1]) * (s - a) / (b - a)


def prob_beyond(dist, s_star, cp):
    """Probability of the price ending beyond s_star in the trade's direction (above for calls)."""
    if s_star is None:
        return 0.0
    pa = p_above(dist, s_star)
    return pa if cp == "C" else 1 - pa


def threshold(fn, cp, spot, target):
    """Price at expiry where fn (return) first reaches target. Calls: lowest such price; puts: highest."""
    a, b = spot * 0.02, spot * 5
    if cp == "C":
        if fn(b) < target:
            return None
        if fn(a) >= target:
            return a
        for _ in range(60):
            mid = (a + b) / 2
            if fn(mid) >= target:
                b = mid
            else:
                a = mid
        return b
    if fn(a) < target:
        return None
    if fn(b) >= target:
        return b
    for _ in range(60):
        mid = (a + b) / 2
        if fn(mid) >= target:
            a = mid
        else:
            b = mid
    return a


# ------------------------------------------------------------------ statistics (primer pages 05, 06, 08)
def wilson(h, n, z=1.96):
    """95% range for a hit rate of h in n."""
    if not n:
        return None
    p = h / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    hw = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(max(0.0, c - hw), 3), round(min(1.0, c + hw), 3)]


def kelly(outcomes):
    """Growth-optimal fraction of the bankroll for weighted returns [(w, R)], R >= -1."""
    outcomes = [(w, r) for w, r in outcomes if w > 0]
    if not outcomes or sum(w * r for w, r in outcomes) <= 0:
        return 0.0

    def g(f):
        return sum(w * math.log(1 + f * r) for w, r in outcomes)
    a, b = 0.0, 0.999
    phi = (math.sqrt(5) - 1) / 2
    c, d = b - phi * (b - a), a + phi * (b - a)
    gc, gd = g(c), g(d)
    for _ in range(60):
        if gc < gd:
            a, c, gc = c, d, gd
            d = a + phi * (b - a)
            gd = g(d)
        else:
            b, d, gd = d, c, gc
            c = b - phi * (b - a)
            gc = g(c)
    return (a + b) / 2


def realized_vol(closes, n=30):
    cl = [closes[k] for k in sorted(closes) if closes[k]]
    cl = cl[-(n + 1):]
    if len(cl) < 15:
        return None
    r = [math.log(cl[i] / cl[i - 1]) for i in range(1, len(cl)) if cl[i - 1] > 0 and cl[i] > 0]
    if len(r) < 10:
        return None
    mu = sum(r) / len(r)
    return math.sqrt(sum((x - mu) ** 2 for x in r) / (len(r) - 1) * 252)


# ------------------------------------------------------------------ history of earnings moves
def past_report_dates(sym: str):
    """Past report dates: SEC filings first, then Nasdaq (which often refuses the data job)."""
    return src.sec_report_dates(sym) or nasdaq_report_dates(sym)


def nasdaq_report_dates(sym: str):
    r = src.get(f"https://api.nasdaq.com/api/company/{sym}/earnings-surprise", "nasdaq",
                headers={"Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com",
                         "Referer": "https://www.nasdaq.com/"}, tries=1, timeout=(5, 15))
    if not r:
        return []
    try:
        rows = ((r.json().get("data") or {}).get("earningsSurpriseTable") or {}).get("rows") or []
    except ValueError:
        return []
    out = []
    for x in rows:
        try:
            out.append(datetime.strptime(x.get("dateReported", ""), "%m/%d/%Y").date())
        except ValueError:
            pass
    return out


def event_moves(closes: dict, dates):
    """2-day window move around each report: close(next session) / close(prior session) - 1.
    The window covers both before-open and after-close reports."""
    days = sorted(closes)
    out = []
    for d in dates:
        iso = d.isoformat()
        prior = [x for x in days if x < iso]
        nxt = [x for x in days if x > iso]
        if prior and nxt:
            a, b = closes[prior[-1]], closes[nxt[0]]
            if a:
                out.append({"date": iso, "move": round(b / a - 1, 4)})
    return out


# ------------------------------------------------------------------ one structure: odds, EV, size, Greeks
def _net(value, st):
    """Return on the trade if the position is worth `value` (mid) at exit: less half the spread, less fees."""
    gross = value - st["exit_cost"]
    if gross <= 0:
        return -1.0
    return max(-1.0, (gross - st["fees_close"]) / st["cost"] - 1)


def evaluate(cp, legs, ctx):
    """legs: [{"sign": +1 buy / -1 sell, "k": strike, "row": chain row}].
    ctx: spot, moves (past report moves), dist (market distribution or None), t1 (years to expiry),
    t_rem (years from the exit day to expiry), sb (base vol after the event), s1 (ATM vol now), conf."""
    c = ctx["conf"]
    spot = ctx["spot"]
    mid = sum(l["sign"] * l["row"]["mid"] for l in legs)
    fill = 0.0
    for l in legs:
        r = l["row"]
        if l["sign"] > 0:
            if r["ask"] <= 0:
                return None
            fill += r["ask"]
        else:
            fill -= r["bid"]
    if fill <= 0 or mid <= 0:
        return None
    fee = c["fee_per_contract"] / 100 * len(legs)
    st = {"cost": fill + fee, "fees_close": fee,
          "exit_cost": sum(max(l["row"]["ask"] - l["row"]["bid"], 0.0) / 2 for l in legs)}
    sign = 1 if cp == "C" else -1

    def pay_exp(s):
        return sum(l["sign"] * (max(0.0, s - l["k"]) if cp == "C" else max(0.0, l["k"] - s)) for l in legs)

    def pay_exit(s):
        return sum(l["sign"] * bs(s, l["k"], ctx["t_rem"], ctx["sb"], cp) for l in legs)

    def r_exp(s):
        return _net(pay_exp(s), st)

    # the stock's own record: past report moves, valued at the exit day (IV back to its base level)
    hist = [_net(pay_exit(spot * (1 + mv)), st) for mv in ctx["moves"]]
    n = len(hist)
    hits = sum(1 for r in hist if r >= 2)
    p_hist = hits / n if n else None
    pp_hist = sum(1 for r in hist if r > 0) / n if n else None
    # the market's odds (risk-neutral, at expiry)
    s200, sbe = threshold(r_exp, cp, spot, 2.0), threshold(r_exp, cp, spot, 1e-9)
    dist = ctx["dist"]
    k = c["shrink_k"]
    wh = n / (n + k)
    if dist:
        p_mkt, pp_mkt = prob_beyond(dist, s200, cp), prob_beyond(dist, sbe, cp)
        mkt = [(w, r_exp(x)) for x, w in zip(dist["x"], dist["m"])]
        ev_mkt = sum(w * r for w, r in mkt)
    else:   # no usable chain: assume a fair price at the mid (you pay only the costs), and no odds
        p_mkt = pp_mkt = None
        ev_mkt = _net(mid, st)
        mkt = [(1.0, ev_mkt)]
    outs = [(wh / n, r) for r in hist] + [((1 - wh) * w, r) for w, r in mkt]
    ev = sum(w * r for w, r in outs)
    f = kelly(outs)

    def blend(a, b):
        return (wh * a if a is not None else 0.0) + ((1 - wh) * b if b is not None else 0.0)
    g = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    for l in legs:
        gr = bs_greeks(spot, l["k"], ctx["t1"], l["row"].get("iv") or ctx["s1"], cp)
        for kk in g:
            g[kk] += l["sign"] * gr[kk]
    rnd = lambda v, d=3: round(v, d) if v is not None else None  # noqa: E731
    return {"mid": round(mid, 2), "fill": round(st["cost"], 2), "exit_cost": round(st["exit_cost"], 3),
            "fees": round(fee, 4),
            "cost_pct": round((st["cost"] - mid + st["exit_cost"] + st["fees_close"]) / mid, 3),
            "need_be": rnd(sign * (sbe / spot - 1), 4) if sbe else None,
            "need_200": rnd(sign * (s200 / spot - 1), 4) if s200 else None,
            "hits": hits, "n": n, "p_hist": rnd(p_hist), "ci": wilson(hits, n),
            "p_mkt": rnd(p_mkt), "p_200": rnd(blend(p_hist, p_mkt) if (n or dist) else None),
            "p_profit": rnd(blend(pp_hist, pp_mkt) if (n or dist) else None),
            "ev_hist": rnd(sum(hist) / n if n else None), "ev_mkt": rnd(ev_mkt), "ev": rnd(ev),
            "kelly": rnd(f), "size": rnd(f * c["kelly_fraction"]),
            "flat": rnd(_net(pay_exit(spot), st)),
            "greeks": {kk: round(v, 4) for kk, v in g.items()},
            "passes": ev > 0}


# ------------------------------------------------------------------ scan
def scan_one(ev, today, hol, bhist, store, cf=None):
    cf = cf or conf()
    sym = ev["symbol"]
    croot = sym.replace(".", "")
    chain = src.cboe_options(croot)
    spot, rows = parse_chain(chain)
    if not spot or not rows:
        return None
    d = date.fromisoformat(ev["date"])
    session = d if ev.get("when") == "bmo" else _next_bday(d, hol)
    exps = sorted({r["exp"] for r in rows.values() if r["exp"] >= session})
    if not exps:
        return None
    exp = exps[0]
    ks = sorted({r["k"] for r in rows.values() if r["exp"] == exp})
    if len(ks) < 4:
        return None
    K = min(ks, key=lambda k: abs(k - spot))
    c, p = leg(rows, exp, "C", K), leg(rows, exp, "P", K)
    if not c or not p or c["mid"] <= 0 or p["mid"] <= 0:
        return None
    im = (c["mid"] + p["mid"]) / spot
    # past moves
    closes = {}
    h = bhist.get(sym)
    if h:
        closes = dict(zip(h["d"], h["c"]))
    if len(closes) < 200:
        rws, _ = src.yahoo_daily(sym.replace(".", "-"), "2y")
        closes = dict(rws or [])
    known = store.setdefault(sym, [])
    dates = {date.fromisoformat(x) for x in known}
    dates |= set(past_report_dates(sym))
    # two sources can give one report on two near dates: count it once
    dates = sorted(x for x in dates if x < today)
    dates = {x for i, x in enumerate(dates) if i == 0 or (x - dates[i - 1]).days > 10}
    store[sym] = sorted({x.isoformat() for x in dates})[-12:]
    hist = event_moves(closes, sorted(dates))[-8:]
    mv = [x["move"] for x in hist]
    avg = sum(abs(x) for x in mv) / len(mv) if mv else None

    # event-only implied move (primer page 04): take the normal-day variance out of the straddle
    t1 = max((exp - today).days, 0.5) / 365
    s1 = atm_iv(spot, t1, c, p)
    sb, sb_src = None, None
    exp2 = next((e for e in exps if (e - exp).days >= 5), None)
    if exp2 and s1:
        ks2 = sorted({r["k"] for r in rows.values() if r["exp"] == exp2})
        if ks2:
            K2 = min(ks2, key=lambda k: abs(k - spot))
            t2 = max((exp2 - today).days, 0.5) / 365
            s2 = atm_iv(spot, t2, leg(rows, exp2, "C", K2), leg(rows, exp2, "P", K2))
            if s2 and t2 > t1:
                fv = (s2 * s2 * t2 - s1 * s1 * t1) / (t2 - t1)   # forward variance after the event expiry
                if fv > 0:
                    sb, sb_src = math.sqrt(fv), "term"
    if sb is None:
        rv = realized_vol(closes)
        if rv:
            sb, sb_src = rv, "realized"
    if sb is None and s1:
        sb, sb_src = 0.6 * s1, "assumed"
    share = 1.0
    if s1 and sb:
        dt = 1 / 365
        tot = s1 * s1 * t1
        share = min(1.0, max(tot - sb * sb * max(t1 - dt, 0.0), sb * sb * dt) / tot)
    im_ev = im * math.sqrt(share)
    ratio = im_ev / avg if avg else None
    t_rem = max((exp - session).days, 0) / 365
    dist = market_dist(rows, exp, spot)
    ctx = {"spot": spot, "moves": mv, "dist": dist, "t1": t1, "t_rem": t_rem, "sb": sb, "s1": s1, "conf": cf}

    def side(cp):
        o = c if cp == "C" else p
        sign = 1 if cp == "C" else -1
        single = evaluate(cp, [{"sign": 1, "k": K, "row": o}], ctx) or {}
        single.update({"k": K, "cost": round(o["mid"], 2), "hit_200": single.get("p_hist"), "iv": o["iv"],
                       "occ": occ(croot, exp.isoformat(), cp, K)})
        # spread: buy ATM, sell the strike near one event move away
        target = spot * (1 + sign * im_ev)
        far = [k for k in ks if (k > K if cp == "C" else k < K)]
        k2 = min(far, key=lambda k: abs(k - target)) if far else None
        sp = None
        if k2:
            o2 = leg(rows, exp, cp, k2)
            if o2 and o2["mid"] > 0 and o["mid"] > o2["mid"]:
                sp = evaluate(cp, [{"sign": 1, "k": K, "row": o}, {"sign": -1, "k": k2, "row": o2}], ctx)
                if sp:
                    cost = o["mid"] - o2["mid"]
                    width = abs(k2 - K)
                    need = sign * (k2 / spot - 1)
                    sp.update({"k2": k2, "cost": round(cost, 2), "max_ret": round((width - cost) / cost, 2),
                               "max_ret_fill": round((width - sp["fill"]) / sp["fill"], 2), "need": round(need, 4),
                               "hit": round(sum(1 for x in mv if sign * x >= need) / len(mv), 2) if mv else None})
        single["spread"] = sp
        evs = [("single", single.get("ev")), ("spread", (sp or {}).get("ev"))]
        evs = [x for x in evs if x[1] is not None]
        single["best"] = max(evs, key=lambda x: x[1])[0] if evs else None
        return single

    call, put = side("C"), side("P")
    # flow: today's volume vs open interest on the event expiry and nearby
    cv = sum(r["vol"] for r in rows.values() if r["cp"] == "C")
    pv = sum(r["vol"] for r in rows.values() if r["cp"] == "P")
    coi = sum(r["oi"] for r in rows.values() if r["cp"] == "C")
    poi = sum(r["oi"] for r in rows.values() if r["cp"] == "P")
    hot = sorted((r for r in rows.values() if r["oi"] > 0 and r["vol"] > 500),
                 key=lambda r: -r["vol"] / max(r["oi"], 1))[:3]
    flow = {"call_vol": cv, "put_vol": pv, "pc_vol": round(pv / cv, 2) if cv else None,
            "pc_oi": round(poi / coi, 2) if coi else None,
            "unusual": [{"cp": r["cp"], "k": r["k"], "exp": r["exp"].isoformat(), "vol": r["vol"], "oi": r["oi"]}
                        for r in hot if r["vol"] > 2 * r["oi"]]}
    # direction: trend vs 50-day and 1-month return
    cl = [closes[k] for k in sorted(closes)]
    vs50 = (spot / (sum(cl[-50:]) / 50) - 1) if len(cl) >= 50 else None
    r1m = (spot / cl[-22] - 1) if len(cl) >= 22 else None
    dir_up = 0.5
    if vs50 is not None and r1m is not None:
        dir_up = max(0.0, min(1.0, 0.5 + 2.5 * vs50 + 1.5 * r1m))

    def best_of(sd):
        cands = [x for x in (sd, sd.get("spread")) if x and x.get("ev") is not None]
        return max(cands, key=lambda x: x["ev"]) if cands else None

    def score(sd, up):
        vol_s = max(0.0, min(1.0, (1.15 - ratio) / 0.6)) if ratio else 0.3
        b = best_of(sd)
        ev_s = max(0.0, min(1.0, (b["ev"] + 0.25) / 0.75)) if b else 0.0
        flow_s = 0.5
        if flow["pc_vol"] is not None:
            flow_s = max(0.0, min(1.0, (1.4 - flow["pc_vol"]) / 1.2)) if up else max(0.0, min(1.0, (flow["pc_vol"] - 0.4) / 1.2))
        return round(100 * (0.25 * vol_s + 0.45 * ev_s + 0.2 * (dir_up if up else 1 - dir_up) + 0.1 * flow_s), 1)

    sc, sp_ = score(call, True), score(put, False)
    top = best_of(call if sc >= sp_ else put)
    return {"symbol": sym, "name": ev.get("name") or "", "date": ev["date"], "when": ev.get("when") or "",
            "session": session.isoformat(), "spot": round(spot, 2), "exp": exp.isoformat(), "dte": (exp - today).days,
            "implied_move": round(im, 4), "implied_event": round(im_ev, 4), "hist": hist,
            "hist_avg": round(avg, 4) if avg else None, "ratio": round(ratio, 2) if ratio else None,
            "vol": {"atm": round(s1, 4) if s1 else None, "base": round(sb, 4) if sb else None, "base_src": sb_src,
                    "event_share": round(share, 3), "t_rem_days": round(t_rem * 365)},
            "market_dist": bool(dist), "call": call, "put": put, "flow": flow,
            "dir": {"vs50": round(vs50, 4) if vs50 is not None else None, "r1m": round(r1m, 4) if r1m is not None else None,
                    "up": round(dir_up, 2)},
            "score_call": sc, "score_put": sp_,
            "wide": bool(top and top["cost_pct"] > cf["max_cost_pct"]), "mcap": ev.get("mcap")}


def _next_bday(d, hol):
    d += timedelta(days=1)
    while d.weekday() >= 5 or d.isoformat() in hol:
        d += timedelta(days=1)
    return d


def scan(cal, today, bhist, store, cf=None, max_names=45, days=16):
    cf = cf or conf()
    hol = set(cal.get("holidays", []))
    evs = [e for e in cal.get("events", []) if e.get("cat") == "earnings"
           and today < date.fromisoformat(e["date"]) <= today + timedelta(days=days)]
    evs.sort(key=lambda e: -(e.get("mcap") or 0))
    evs = evs[:max_names]
    from concurrent.futures import ThreadPoolExecutor

    def one(e):
        if src.time_left() < 90:
            return None
        try:
            return scan_one(e, today, hol, bhist, store, cf)
        except Exception as ex:  # one bad chain must not stop the scan
            src.note("option_scan", False, f"{e['symbol']}: {type(ex).__name__} {ex}")
            return None
    with ThreadPoolExecutor(max_workers=4) as ex:
        rows = [r for r in ex.map(one, evs) if r]
    rows.sort(key=lambda r: -max(r["score_call"], r["score_put"]))
    tested = [s for r in rows for sd in (r["call"], r["put"]) for s in (sd, sd.get("spread")) if s and s.get("ev") is not None]
    return {"updated": int(src.now_et().timestamp()), "asof": src.now_et().isoformat(timespec="minutes"),
            "rules": RULES, "window_days": days, "candidates": len(evs), "rows": rows,
            "tested": len(tested), "passed": sum(1 for s in tested if s["passes"]),
            "settings": {k: cf[k] for k in DEFAULTS},
            "note": "Model estimate from Cboe delayed option prices. Past moves use a 2-day window around each report "
                    "date (Nasdaq dates, Yahoo closes). Not a recommendation."}


# ------------------------------------------------------------------ paper record of every structure tested (page 06)
def in_session(asof: str) -> bool:
    """True if a scan time (ISO, Eastern) is inside regular trading hours. Quotes after the close are often wide."""
    try:
        hm = int(asof[11:13]) * 60 + int(asof[14:16])
    except (ValueError, IndexError):
        return True
    return 9 * 60 + 30 <= hm <= 16 * 60


def paper_add(scan_out, paper):
    """Write each tested structure to the paper record. Later scans before the event replace the entry,
    but a scan after the close does not replace one made in trading hours (its quotes are wider)."""
    if not scan_out:
        return paper
    day = (scan_out.get("asof") or "")[:10]
    live = in_session(scan_out.get("asof") or "")
    for r in scan_out.get("rows") or []:
        vol = r.get("vol") or {}
        if not vol.get("base"):
            continue
        for cp, sd, score in (("C", r["call"], r["score_call"]), ("P", r["put"], r["score_put"])):
            for typ, st in (("single", sd), ("spread", sd.get("spread"))):
                if not st or st.get("ev") is None or "k" not in sd:
                    continue
                pid = f"{r['session']}:{r['symbol']}:{cp}:{typ}"
                old = paper.get(pid)
                if old and (old.get("status") != "open" or (old.get("live") and not live)):
                    continue
                legs = [["buy", cp, sd["k"]]] + ([["sell", cp, st["k2"]]] if typ == "spread" else [])
                paper[pid] = {"id": pid, "sym": r["symbol"], "event": r["date"], "when": r.get("when"),
                              "session": r["session"], "exp": r["exp"], "cp": cp, "type": typ, "legs": legs,
                              "spot": r["spot"], "cost": st["fill"], "mid": st["mid"], "exit_cost": st["exit_cost"],
                              "fees": st["fees"], "sb": vol["base"], "t_rem": vol.get("t_rem_days", 0),
                              "p_200": st.get("p_200"), "p_mkt": st.get("p_mkt"), "p_hist": st.get("p_hist"),
                              "n": st.get("n"), "ev": st.get("ev"), "size": st.get("size"), "score": score,
                              "passes": bool(st.get("passes")), "rules": scan_out.get("rules", RULES),
                              "scanned": day, "live": live, "status": "open"}
    return paper


def paper_value(x, s):
    t = (x.get("t_rem") or 0) / 365
    return sum((1 if a == "buy" else -1) * bs(s, float(k), t, x["sb"], cp) for a, cp, k in x["legs"])


def paper_settle(paper, today, bhist, max_fetch=25):
    """Settle open paper trades at the close of the first session after the report."""
    due = {}
    for x in paper.values():
        if x.get("status") == "open" and x["session"] < today.isoformat():
            due.setdefault(x["sym"], []).append(x)
    fetched = 0
    for sym, items in due.items():
        closes = {}
        h = bhist.get(sym)
        if h:
            closes = dict(zip(h["d"], h["c"]))
        need = {x["session"] for x in items}
        if not need <= set(closes):
            if fetched >= max_fetch or src.time_left() < 60:
                continue
            fetched += 1
            rws, _ = src.yahoo_daily(sym.replace(".", "-"), "3mo")
            closes.update(dict(rws or []))
        for x in items:
            s = closes.get(x["session"])
            if not s:
                if (today - date.fromisoformat(x["session"])).days > 10:
                    x["status"] = "void"
                continue
            st = {"cost": x["cost"], "exit_cost": x.get("exit_cost") or 0, "fees_close": x.get("fees") or 0}
            ret = _net(paper_value(x, s), st)
            x.update({"status": "settled", "settled": today.isoformat(), "s_exit": round(s, 2),
                      "move": round(s / x["spot"] - 1, 4), "ret": round(ret, 3), "hit": ret >= 2, "profit": ret > 0})
    # keep the newest settled trades
    done = sorted((x for x in paper.values() if x.get("status") in ("settled", "void")), key=lambda x: x["session"])
    for x in done[:-PAPER_KEEP] if len(done) > PAPER_KEEP else []:
        paper.pop(x["id"], None)
    return paper


def _brier(items, key):
    pairs = [(x[key], 1.0 if x.get("hit") else 0.0) for x in items if x.get(key) is not None]
    if not pairs:
        return None
    return {"score": round(sum((p - o) ** 2 for p, o in pairs) / len(pairs), 4), "n": len(pairs)}


def _group_stats(items):
    if not items:
        return {"n": 0}
    ev = {}
    for x in items:
        ev.setdefault((x["sym"], x["session"]), []).append(x["ret"])
    per = [sum(v) / len(v) for v in ev.values()]   # one number per event: structures on one event move together
    mu = sum(per) / len(per)
    t = None
    if len(per) >= 3:
        sd = math.sqrt(sum((v - mu) ** 2 for v in per) / (len(per) - 1))
        t = round(mu / sd * math.sqrt(len(per)), 2) if sd > 0 else None
    return {"n": len(items), "events": len(per), "avg": round(sum(x["ret"] for x in items) / len(items), 3),
            "hit": round(sum(1 for x in items if x.get("hit")) / len(items), 3),
            "win": round(sum(1 for x in items if x.get("profit")) / len(items), 3), "t": t}


def record_stats(paper, rules=RULES):
    """Calibration of the scan's odds (page 05) and the record of what passed vs what did not (page 06)."""
    all_s = [x for x in paper.values() if x.get("status") == "settled"]
    s = [x for x in all_s if x.get("rules") == rules]
    out = {"rules": rules, "n": len(s), "open": sum(1 for x in paper.values() if x.get("status") == "open"),
           "older": len(all_s) - len(s)}
    if not s:
        return out
    out["events"] = len({(x["sym"], x["session"]) for x in s})
    out["base_rate"] = round(sum(1 for x in s if x.get("hit")) / len(s), 3)
    out["brier"] = {"model": _brier(s, "p_200"), "market": _brier(s, "p_mkt"),
                    "history": _brier([x for x in s if x.get("n")], "p_hist")}
    edges = [0, 0.05, 0.10, 0.20, 0.35, 1.01]
    out["buckets"] = []
    for a, b in zip(edges, edges[1:]):
        bx = [x for x in s if x.get("p_200") is not None and a <= x["p_200"] < b]
        if bx:
            out["buckets"].append({"lo": a, "hi": min(b, 1.0), "n": len(bx),
                                   "pred": round(sum(x["p_200"] for x in bx) / len(bx), 3),
                                   "obs": round(sum(1 for x in bx if x.get("hit")) / len(bx), 3)})
    out["passed"] = _group_stats([x for x in s if x.get("passes")])
    out["failed"] = _group_stats([x for x in s if not x.get("passes")])
    return out


# ------------------------------------------------------------------ daily option search files (written by Claude)
def build_files(out_dir: Path):
    odir = ROOT / "options"
    days = sorted({p.stem for p in odir.glob("20??-??-??.json")}, reverse=True) if odir.exists() else []
    (out_dir / "options").mkdir(parents=True, exist_ok=True)
    index, latest = [], None
    for d in days:
        try:
            j = json.loads((odir / f"{d}.json").read_text(encoding="utf-8"))
        except ValueError:
            continue
        j["date"] = d
        (out_dir / "options" / f"{d}.json").write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")
        ideas = j.get("ideas") or []
        index.append({"date": d, "n": len(ideas) + len(j.get("index_spreads") or []), "top": [f"{i.get('ticker', '')} {i.get('structure', '')}".strip() for i in ideas[:3]],
                      "vix": j.get("vix")})
        if latest is None:
            latest = j
    (out_dir / "options" / "index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return index, latest


# ------------------------------------------------------------------ idea tracker
def idea_id(day, i):
    legs = "-".join(f"{l.get('action', 'buy')[0]}{l.get('type', '')}{l.get('strike')}@{l.get('expiry')}" for l in i.get("legs") or [])
    return f"{day}:{i.get('ticker', '')}:{legs}"


def entry_limit(x):
    """The highest price the idea allows ("pay no more than 6.00" in the entry text), or None."""
    m = re.search(r"no more than\s*(?:about\s*)?\$?\s*(\d+(?:\.\d+)?|\.\d+)", x.get("entry_note") or "", re.I)
    return float(m.group(1)) if m else None


def _skip(x, today, lim, seen):
    """The price was above the limit: the idea was not entered, so it has no return."""
    x.update({"status": "skipped", "closed": today.isoformat(), "limit": lim, "entry": None, "entry_fill": None,
              "ret": None, "ret_fill": None, "best": None, "greeks": None,
              "note": f"Not entered: the price ({seen:.2f}) was above the limit ({lim:.2f})"})


def expiry_value(x, close_on):
    """Value of an expired idea: each leg at the close on its own expiry day. None if a close is missing."""
    val = 0.0
    for l in x["legs"]:
        s = close_on(x["ticker"], l["expiry"])
        if not s:
            return None
        k = float(l["strike"])
        v = max(0.0, s - k) if l["type"] == "C" else max(0.0, k - s)
        val += (1 if l.get("action", "buy") == "buy" else -1) * v * float(l.get("qty", 1))
    return round(val, 2)


def _settle(x, today, val, spot):
    exp = max(l["expiry"] for l in x["legs"])
    x["value"] = x["value_fill"] = val
    x["spot"] = spot
    x["ret"] = round(val / x["entry"] - 1, 3) if x.get("entry") else None
    x["ret_fill"] = round(val / x["entry_fill"] - 1, 3) if (x.get("entry_fill") or 0) > 0 else None
    marks = [m for m in (x.get("marks") or []) if m[0] < exp]
    x["marks"] = (marks + [[exp, val]])[-40:]
    if x.get("entry"):
        x["best"] = round(max(m[1] for m in x["marks"]) / x["entry"] - 1, 3)
    x["greeks"] = None
    x.update({"status": "closed", "closed": x.get("closed") or today.isoformat(), "settled_at": exp})


def track(index_days, ideas_log: dict, today, need_prices: bool, bhist=None):
    """Add new ideas from the option search files; price open ideas from the Cboe chain.
    Values at the mid, and at fill prices (entry at the ask/bid, exit at the bid/ask). Greeks per idea."""
    odir = ROOT / "options"
    for d in index_days:
        try:
            j = json.loads((odir / f"{d}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for kind in ("ideas", "index_spreads", "leaps", "long_shots"):
          for i in j.get(kind) or []:
            if not i.get("legs"):
                continue
            iid = idea_id(d, i)
            if iid not in ideas_log:
                ideas_log[iid] = {"id": iid, "kind": kind, "flagged": d, "ticker": i.get("ticker"), "structure": i.get("structure"),
                                  "side": i.get("side"), "event_date": i.get("event_date"), "legs": i["legs"],
                                  "score": i.get("score"), "entry_note": i.get("entry"), "exit_rules": i.get("exit_rules"),
                                  "entry": None, "status": "open", "marks": []}
                for k in ("p_200", "p_mkt", "size", "rules"):   # numbers from the option search, when it writes them
                    if i.get(k) is not None:
                        ideas_log[iid][k] = i[k]
    closes = {}

    def close_on(sym, day):
        h = (bhist or {}).get(sym)
        if h and day in h["d"]:
            return h["c"][h["d"].index(day)]
        if sym not in closes:
            y = {"SPX": "^GSPC", "NDX": "^NDX", "RUT": "^RUT", "VIX": "^VIX"}.get(sym, sym.replace(".", "-"))
            closes[sym] = dict(src.yahoo_daily(y, "3mo")[0] or []) if src.time_left() > 30 else {}
        return closes[sym].get(day)

    for x in ideas_log.values():
        lim = entry_limit(x)
        # ideas from before the limit check: the first price was above the limit, so the rule did not allow the trade
        if "limit" not in x and x.get("entry") is not None:
            x["limit"] = lim
            paid = x.get("entry_fill") or x["entry"]
            if lim is not None and paid > lim + 1e-9:
                _skip(x, today, lim, paid)
        # expired: settle at the close on the expiry day, not at a later price
        if x["status"] in ("open", "closed") and x.get("entry") is not None and not x.get("settled_at") \
                and max(l["expiry"] for l in x["legs"]) < today.isoformat():
            v = expiry_value(x, close_on)
            if v is not None:
                _settle(x, today, v, close_on(x["ticker"], max(l["expiry"] for l in x["legs"])))
    if not need_prices:
        return ideas_log
    open_ideas = [x for x in ideas_log.values() if x["status"] == "open"]
    roots = sorted({x["ticker"] for x in open_ideas if x.get("ticker")})
    chains = {}
    for r in roots:
        if src.time_left() < 60:
            break
        sym = {"SPX": "_SPX", "NDX": "_NDX", "RUT": "_RUT", "VIX": "_VIX"}.get(r, r.replace(".", ""))
        chains[r] = parse_chain(src.cboe_options(sym))
    for x in open_ideas:
        spot, rows = chains.get(x["ticker"], (None, {}))
        if not spot:
            continue
        val, ent_f, exit_f, ok = 0.0, 0.0, 0.0, True
        gk = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
        last_exp = max(l["expiry"] for l in x["legs"])
        for l in x["legs"]:
            root = {"SPX": "SPXW", "NDX": "NDXP"}.get(x["ticker"], x["ticker"].replace(".", ""))
            sym = occ(root, l["expiry"], l["type"], float(l["strike"]))
            r = rows.get(sym) or rows.get(occ(x["ticker"].replace(".", ""), l["expiry"], l["type"], float(l["strike"])))
            k = float(l["strike"])
            buy = l.get("action", "buy") == "buy"
            q = float(l.get("qty", 1))
            if r is None and date.fromisoformat(l["expiry"]) < today:
                mid = max(0.0, spot - k) if l["type"] == "C" else max(0.0, k - spot)
                bid = ask = mid
                iv = None
            elif r is None:
                ok = False
                break
            else:
                mid, bid, ask, iv = r["mid"], r["bid"] or 0.0, r["ask"] or r["mid"], r.get("iv")
            sgn = 1 if buy else -1
            val += sgn * mid * q
            ent_f += (ask if buy else -bid) * q       # what the entry costs at fill prices
            exit_f += (bid if buy else -ask) * q      # what you get if you close now at fill prices
            t = max((date.fromisoformat(l["expiry"]) - today).days, 0) / 365
            gr = bs_greeks(spot, k, t, iv, l["type"])
            for kk in gk:
                gk[kk] += sgn * q * gr[kk]
        if not ok:
            continue
        val = round(val, 2)
        if x["entry"] is None:
            # enter only at or below the limit, on the first day that has a price; after that the idea is skipped
            lim = entry_limit(x)
            x["limit"] = lim
            paid = ent_f if ent_f > 0 else val
            if lim is not None and paid > lim + 1e-9:
                if x.setdefault("quoted", today.isoformat()) < today.isoformat() or last_exp <= today.isoformat():
                    _skip(x, today, lim, paid)
                else:
                    x["note"] = f"Waiting: the price ({paid:.2f}) is above the limit ({lim:.2f})"
                continue
            if x.get("quoted", today.isoformat()) < today.isoformat():
                _skip(x, today, lim, paid) if lim is not None else None
                if x["status"] == "skipped":
                    x["note"] = f"Not entered: the price stayed above the limit ({lim:.2f}) on the entry day"
                    continue
            x.pop("note", None)
            x["entry"] = val
            x["entry_fill"] = round(ent_f, 2)
            x["entry_spot"] = spot
            x["entry_date"] = today.isoformat()
        x["value"] = val
        x["value_fill"] = round(exit_f, 2)
        x["spot"] = spot
        x["ret"] = round(val / x["entry"] - 1, 3) if x["entry"] else None
        x["ret_fill"] = round(exit_f / x["entry_fill"] - 1, 3) if x.get("entry_fill") and x["entry_fill"] > 0 else None
        x["best"] = max(x.get("best") or -1, x["ret"] or -1)
        x["greeks"] = {kk: round(v, 4) for kk, v in gk.items()}
        marks = [m for m in (x.get("marks") or []) if m[0] != today.isoformat()]
        x["marks"] = (marks + [[today.isoformat(), val]])[-40:]
        if date.fromisoformat(last_exp) < today:
            x["status"] = "closed"
            x["closed"] = today.isoformat()
    return ideas_log
