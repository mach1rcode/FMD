"""Option search support: a quantitative pre-earnings scan, the daily option search files,
and a tracker that prices every flagged idea from the Cboe delayed option chain.

Scan rules follow the saved "option search" v2:
  - earnings in the next 2 weeks, liquid names
  - implied move (ATM straddle at the first expiry after the event) vs the stock's past earnings moves
  - expected-value check: the move needed for a +200% result vs how often the stock made that move
  - direction factor (trend), flow as a tiebreaker; calls, puts, and call/put spreads
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import sources as src

ROOT = Path(__file__).resolve().parent.parent
OPT_RE = re.compile(r"^([A-Z.]+?)(\d{6})([CP])(\d{8})$")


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


# ------------------------------------------------------------------ history of earnings moves
def past_report_dates(sym: str):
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


# ------------------------------------------------------------------ scan
def scan_one(ev, today, hol, bhist, store):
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
    # liquidity: skip very wide markets
    spread_pct = ((c["ask"] - c["bid"]) / c["mid"]) if c["bid"] > 0 else 1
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
    dates = {x for x in dates if x < today}
    store[sym] = sorted({x.isoformat() for x in dates})[-12:]
    hist = event_moves(closes, sorted(dates))[-8:]
    mv = [x["move"] for x in hist]
    avg = sum(abs(x) for x in mv) / len(mv) if mv else None
    ratio = im / avg if avg else None

    def side(cp):
        o = c if cp == "C" else p
        sign = 1 if cp == "C" else -1
        need_be = sign * ((K + sign * o["mid"]) / spot - 1)
        need_200 = sign * ((K + sign * 3 * o["mid"]) / spot - 1)
        hit = sum(1 for x in mv if sign * x >= need_200) / len(mv) if mv else None
        # spread: buy ATM, sell the strike near one implied move away
        target = spot * (1 + sign * im)
        far = [k for k in ks if (k > K if cp == "C" else k < K)]
        k2 = min(far, key=lambda k: abs(k - target)) if far else None
        sp = None
        if k2:
            o2 = leg(rows, exp, cp, k2)
            if o2 and o2["mid"] > 0 and o["mid"] > o2["mid"]:
                cost = o["mid"] - o2["mid"]
                width = abs(k2 - K)
                need = sign * (k2 / spot - 1)
                sp = {"k2": k2, "cost": round(cost, 2), "max_ret": round((width - cost) / cost, 2),
                      "need": round(need, 4),
                      "hit": round(sum(1 for x in mv if sign * x >= need) / len(mv), 2) if mv else None}
        return {"k": K, "cost": round(o["mid"], 2), "need_be": round(need_be, 4), "need_200": round(need_200, 4),
                "hit_200": round(hit, 2) if hit is not None else None, "spread": sp, "iv": o["iv"],
                "occ": occ(croot, exp.isoformat(), cp, K)}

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

    def score(sd, up):
        vol_s = max(0.0, min(1.0, (1.15 - ratio) / 0.6)) if ratio else 0.3
        ev_s = max(sd["hit_200"] or 0, (sd["spread"] or {}).get("hit") or 0 if (sd["spread"] or {}).get("max_ret", 0) >= 2 else 0)
        flow_s = 0.5
        if flow["pc_vol"] is not None:
            flow_s = max(0.0, min(1.0, (1.4 - flow["pc_vol"]) / 1.2)) if up else max(0.0, min(1.0, (flow["pc_vol"] - 0.4) / 1.2))
        return round(100 * (0.35 * vol_s + 0.35 * ev_s + 0.2 * (dir_up if up else 1 - dir_up) + 0.1 * flow_s), 1)

    return {"symbol": sym, "name": ev.get("name") or "", "date": ev["date"], "when": ev.get("when") or "",
            "session": session.isoformat(), "spot": round(spot, 2), "exp": exp.isoformat(), "dte": (exp - today).days,
            "implied_move": round(im, 4), "hist": hist, "hist_avg": round(avg, 4) if avg else None,
            "ratio": round(ratio, 2) if ratio else None, "call": call, "put": put, "flow": flow,
            "dir": {"vs50": round(vs50, 4) if vs50 is not None else None, "r1m": round(r1m, 4) if r1m is not None else None,
                    "up": round(dir_up, 2)},
            "score_call": score(call, True), "score_put": score(put, False),
            "wide": spread_pct > 0.25, "mcap": ev.get("mcap")}


def _next_bday(d, hol):
    d += timedelta(days=1)
    while d.weekday() >= 5 or d.isoformat() in hol:
        d += timedelta(days=1)
    return d


def scan(cal, today, bhist, store, max_names=45, days=16):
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
            return scan_one(e, today, hol, bhist, store)
        except Exception as ex:  # one bad chain must not stop the scan
            src.note("option_scan", False, f"{e['symbol']}: {type(ex).__name__} {ex}")
            return None
    with ThreadPoolExecutor(max_workers=4) as ex:
        rows = [r for r in ex.map(one, evs) if r]
    rows.sort(key=lambda r: -max(r["score_call"], r["score_put"]))
    return {"updated": int(src.now_et().timestamp()), "asof": src.now_et().isoformat(timespec="minutes"),
            "window_days": days, "candidates": len(evs), "rows": rows,
            "note": "Model estimate from Cboe delayed option prices (mid of bid/ask). Past moves use a 2-day window "
                    "around each report date (Nasdaq dates, Yahoo closes). Not a recommendation."}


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


def track(index_days, ideas_log: dict, today, need_prices: bool):
    """Add new ideas from the option search files; price open ideas from the Cboe chain."""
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
        val, ok = 0.0, True
        last_exp = max(l["expiry"] for l in x["legs"])
        for l in x["legs"]:
            root = {"SPX": "SPXW", "NDX": "NDXP"}.get(x["ticker"], x["ticker"].replace(".", ""))
            sym = occ(root, l["expiry"], l["type"], float(l["strike"]))
            r = rows.get(sym) or rows.get(occ(x["ticker"].replace(".", ""), l["expiry"], l["type"], float(l["strike"])))
            if r is None and date.fromisoformat(l["expiry"]) < today:
                k = float(l["strike"])
                mid = max(0.0, spot - k) if l["type"] == "C" else max(0.0, k - spot)
            elif r is None:
                ok = False
                break
            else:
                mid = r["mid"]
            q = float(l.get("qty", 1))
            val += (mid if l.get("action", "buy") == "buy" else -mid) * q
        if not ok:
            continue
        val = round(val, 2)
        if x["entry"] is None:
            x["entry"] = val
            x["entry_spot"] = spot
            x["entry_date"] = today.isoformat()
        x["value"] = val
        x["spot"] = spot
        x["ret"] = round(val / x["entry"] - 1, 3) if x["entry"] else None
        x["best"] = max(x.get("best") or -1, x["ret"] or -1)
        marks = [m for m in (x.get("marks") or []) if m[0] != today.isoformat()]
        x["marks"] = (marks + [[today.isoformat(), val]])[-40:]
        if date.fromisoformat(last_exp) < today:
            x["status"] = "closed"
            x["closed"] = today.isoformat()
    return ideas_log
