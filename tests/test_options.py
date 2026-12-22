"""Checks for the option scan math: market odds from the strike chain, fair-price EV, costs, blending,
Kelly size, the event-only implied move, the paper record and the idea tracker. Synthetic chains only."""
import math
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import options as op  # noqa: E402
import sources as src  # noqa: E402

TODAY = date(2026, 12, 16)


def chain(spot, exps, vol_fn, step, spread=0.0, lo=0.6, hi=1.6, root="TST"):
    """Black-Scholes chain. vol_fn(exp) -> total vol to that expiry. spread = bid/ask half-width as a share of value."""
    opts = []
    for e in exps:
        t = (e - TODAY).days / 365
        iv = vol_fn(e)
        k = round(spot * lo / step) * step
        while k <= spot * hi:
            for cp in "CP":
                px = op.bs(spot, k, t, iv, cp)
                if px < 0.005:
                    continue
                bid, ask = px * (1 - spread), px * (1 + spread)
                opts.append({"option": f"{root}{e.strftime('%y%m%d')}{cp}{int(round(k * 1000)):08d}", "iv": iv,
                             "bid": round(bid, 4), "ask": round(ask, 4), "open_interest": 1000, "volume": 100})
            k = round(k + step, 6)
    return {"data": {"current_price": spot, "options": opts}}


def check(name, cond, detail=""):
    if not cond:
        raise SystemExit(f"FAIL {name} {detail}")
    print(f"ok   {name} {detail}")


def test_market_dist():
    spot, iv, e = 100.0, 0.5, TODAY + timedelta(days=30)
    _, rows = op.parse_chain(chain(spot, [e], lambda x: iv, 1.0))
    d = op.market_dist(rows, e, spot)
    t = 30 / 365
    check("masses sum to 1", abs(sum(d["m"]) - 1) < 1e-9)
    worst = 0.0
    for k in (80, 90, 100, 110, 125):
        d2 = (math.log(spot / k) - 0.5 * iv * iv * t) / (iv * math.sqrt(t))
        worst = max(worst, abs(op.p_above(d, k) - op.ncdf(d2)))
    check("P(S > K) matches the model", worst < 0.02, f"max error {worst:.4f}")
    for k in (95, 100, 115):
        ev = sum(m * max(0, x - k) for x, m in zip(d["x"], d["m"]))
        px = op.bs(spot, k, t, iv, "C")
        check(f"E_q[call {k}] = price", abs(ev / px - 1) < 0.03, f"{ev:.3f} vs {px:.3f}")


def ctx_for(rows, e, spot, moves, fee=0.0, k=5.0, t_rem=0.0, sb=0.4):
    cf = op.conf({"options": {"fee_per_contract": fee, "shrink_k": k}})
    return {"spot": spot, "moves": moves, "dist": op.market_dist(rows, e, spot), "t1": (e - TODAY).days / 365,
            "t_rem": t_rem, "sb": sb, "s1": 0.5, "conf": cf}


def test_fair_price_and_costs():
    spot, e = 100.0, TODAY + timedelta(days=2)
    _, rows = op.parse_chain(chain(spot, [e], lambda x: 0.8, 1.0, lo=0.7, hi=1.4))
    c = op.leg(rows, e, "C", 100.0)
    r = op.evaluate("C", [{"sign": 1, "k": 100.0, "row": c}], ctx_for(rows, e, spot, []))
    check("fair price, no costs: EV near 0", abs(r["ev"]) < 0.03, f"EV {r['ev']}")
    check("fair price: +200% odds below 1 in 3 (Markov)", r["p_mkt"] <= 1 / 3, f"p_mkt {r['p_mkt']}")
    _, rows2 = op.parse_chain(chain(spot, [e], lambda x: 0.8, 1.0, spread=0.06, lo=0.7, hi=1.4))
    c2 = op.leg(rows2, e, "C", 100.0)
    r2 = op.evaluate("C", [{"sign": 1, "k": 100.0, "row": c2}], ctx_for(rows2, e, spot, [], fee=0.65))
    check("with spread and fees: EV below 0, does not pass", r2["ev"] < -0.05 and not r2["passes"], f"EV {r2['ev']}")
    check("fill above mid", r2["fill"] > r2["mid"], f"{r2['fill']} vs {r2['mid']}")
    check("cost share counts the round trip", 0.10 < r2["cost_pct"] < 0.2, f"{r2['cost_pct']}")
    check("no Kelly size without an edge", r2["kelly"] == 0)


def test_blend():
    spot, e = 100.0, TODAY + timedelta(days=2)
    _, rows = op.parse_chain(chain(spot, [e], lambda x: 0.8, 1.0, lo=0.7, hi=1.4))
    c = op.leg(rows, e, "C", 100.0)
    moves = [0.25, 0.22, 0.30, 0.20, 0.28]       # every past report was a big up move
    r = op.evaluate("C", [{"sign": 1, "k": 100.0, "row": c}], ctx_for(rows, e, spot, moves, k=5))
    want = 0.5 * 1.0 + 0.5 * r["p_mkt"]
    check("blend = (n*p_hist + k*p_mkt)/(n+k)", abs(r["p_200"] - want) < 0.002, f"{r['p_200']} vs {want:.3f}")
    check("5 of 5: 95% range", r["ci"][0] > 0.5 and r["ci"][1] == 1.0, f"{r['ci']}")
    check("edge gives a size", r["passes"] and r["kelly"] > 0 and abs(r["size"] - r["kelly"] / 2) < 0.002,
          f"kelly {r['kelly']} size {r['size']}")
    r0 = op.evaluate("C", [{"sign": 1, "k": 100.0, "row": c}], ctx_for(rows, e, spot, moves, k=1e9))
    check("all weight on the market: no edge", abs(r0["ev"]) < 0.03, f"EV {r0['ev']}")


def test_kelly_and_wilson():
    check("Kelly p=0.4, b=2 -> 10%", abs(op.kelly([(0.4, 2.0), (0.6, -1.0)]) - 0.1) < 0.002)
    check("Kelly p=0.3, b=2 -> 0", op.kelly([(0.3, 2.0), (0.7, -1.0)]) == 0)
    check("Wilson 2 of 5", op.wilson(2, 5) == [0.118, 0.769], f"{op.wilson(2, 5)}")


def test_event_move_and_scan():
    spot, sb, se = 50.0, 0.30, 0.07            # base vol 30%; event day std 7%
    ev_day = TODAY + timedelta(days=9)         # Fri Dec 25 is a holiday in real life; the test does not care
    exps = [TODAY + timedelta(days=16), TODAY + timedelta(days=30), TODAY + timedelta(days=58)]

    def vol(e):
        t = (e - TODAY).days / 365
        return math.sqrt((sb * sb * t + se * se) / t)
    ch = chain(spot, exps, vol, 0.5, spread=0.02, lo=0.5, hi=1.8)
    # 300 days of closes with 8 reports that moved +-10%
    days, closes, px = [], [], spot
    report = []
    d = TODAY - timedelta(days=430)
    i = 0
    while d < TODAY:
        if d.weekday() < 5:
            days.append(d.isoformat())
            closes.append(px)
            i += 1
            if i % 60 == 30:
                report.append(d + timedelta(days=1) if (d + timedelta(days=1)).weekday() < 5 else d + timedelta(days=3))
                px *= 1.10 if len(report) % 2 else 0.90
        d += timedelta(days=1)
    closes[-1] = spot
    old = (src.cboe_options, op.past_report_dates)
    src.cboe_options = lambda s: ch
    op.past_report_dates = lambda s: report
    try:
        row = op.scan_one({"symbol": "TST", "date": ev_day.isoformat(), "when": "amc"}, TODAY, set(),
                          {"TST": {"d": days, "c": closes}}, {}, op.conf())
    finally:
        src.cboe_options, op.past_report_dates = old
    check("scan row", row is not None)
    check("base vol from the term structure", row["vol"]["base_src"] == "term" and abs(row["vol"]["base"] - sb) < 0.02,
          f"{row['vol']}")
    want = math.sqrt(2 / math.pi) * se
    check("event-only implied move", abs(row["implied_event"] - want) < 0.01 and row["implied_event"] < row["implied_move"],
          f"{row['implied_event']} vs {want:.4f} (straddle {row['implied_move']})")
    check("history found", len(row["hist"]) >= 5, f"{len(row['hist'])} reports")
    c = row["call"]
    check("call has odds, EV, size and Greeks", all(k in c for k in ("p_200", "p_mkt", "ev", "size", "greeks", "flat")))
    check("flat stock loses (theta and crush)", c["flat"] < 0, f"{c['flat']}")
    check("spread built", c["spread"] and c["spread"]["k2"] > c["k"])
    return row


def test_paper(row):
    scan_out = {"asof": "2026-12-16T16:40-05:00", "rules": op.RULES, "rows": [row]}
    paper = op.paper_add(scan_out, {})
    check("paper record: 4 structures", len(paper) == 4, f"{len(paper)}")
    sess = row["session"]
    cost0 = paper[f"{sess}:TST:C:single"]["cost"]
    late = dict(row, call=dict(row["call"], fill=cost0 * 2))
    op.paper_add({"asof": "2026-12-16T16:40-05:00", "rules": op.RULES, "rows": [late]}, paper)
    check("after-close scan replaces an after-close entry", paper[f"{sess}:TST:C:single"]["cost"] == cost0 * 2)
    op.paper_add({"asof": "2026-12-16T10:05-05:00", "rules": op.RULES, "rows": [row]}, paper)
    op.paper_add({"asof": "2026-12-16T16:40-05:00", "rules": op.RULES, "rows": [late]}, paper)
    check("after-close scan keeps the in-session entry", paper[f"{sess}:TST:C:single"]["cost"] == cost0)
    hist = {"TST": {"d": [sess], "c": [row["spot"] * 1.2]}}
    op.paper_settle(paper, date.fromisoformat(sess) + timedelta(days=1), hist)
    call = paper[f"{sess}:TST:C:single"]
    put = paper[f"{sess}:TST:P:single"]
    check("settled", call["status"] == "settled" and put["status"] == "settled")
    check("+20% move: call wins, put loses", call["ret"] > 1 and put["ret"] == -1, f"{call['ret']} / {put['ret']}")
    stats = op.record_stats(paper)
    check("record stats", stats["n"] == 4 and stats["events"] == 1 and stats["brier"]["model"]["n"] == 4, f"{stats}")


def test_tracker():
    spot, e = 100.0, TODAY + timedelta(days=20)
    ch = chain(spot, [e], lambda x: 0.4, 5.0, spread=0.05, lo=0.8, hi=1.2)
    ideas = {"x": {"id": "x", "ticker": "TST", "status": "open", "entry": None, "marks": [],
                   "legs": [{"action": "buy", "type": "C", "strike": 100, "expiry": e.isoformat(), "qty": 1},
                            {"action": "sell", "type": "C", "strike": 110, "expiry": e.isoformat(), "qty": 1}]}}
    old = src.cboe_options
    src.cboe_options = lambda s: ch
    try:
        op.track([], ideas, TODAY, True)
    finally:
        src.cboe_options = old
    x = ideas["x"]
    check("tracker: fill entry above mid", x["entry_fill"] > x["entry"], f"{x['entry_fill']} vs {x['entry']}")
    check("tracker: fill return below 0 at once", x["ret_fill"] < 0 and x["ret"] == 0, f"{x['ret_fill']}")
    check("tracker: spread Greeks", 0 < x["greeks"]["delta"] < 0.5 and x["greeks"]["vega"] != 0, f"{x['greeks']}")


def test_limit_and_expiry():
    spot, e = 100.0, TODAY + timedelta(days=20)
    ch = chain(spot, [e], lambda x: 0.4, 5.0, spread=0.05, lo=0.8, hi=1.2)
    legs = [{"action": "buy", "type": "C", "strike": 100, "expiry": e.isoformat(), "qty": 1}]
    mk = lambda i, note: {"id": i, "ticker": "TST", "status": "open", "entry": None, "marks": [], "legs": legs, "entry_note": note}
    ideas = {"hi": mk("hi", "Debit about 0.40. Pay no more than 0.50."), "ok": mk("ok", "Pay no more than $90.00."), "no": mk("no", "Enter late.")}
    old = src.cboe_options, src.yahoo_daily
    src.cboe_options, src.yahoo_daily = (lambda s: ch), (lambda *a: ([], {}))
    try:
        op.track([], ideas, TODAY, True)
        check("limit: a price above the limit does not enter", ideas["hi"]["entry"] is None and ideas["hi"]["status"] == "open", ideas["hi"].get("note", ""))
        check("limit: a price below the limit enters", ideas["ok"]["entry"] and ideas["no"]["entry"])
        op.track([], ideas, TODAY + timedelta(days=1), True)
        check("limit: skipped on the next day", ideas["hi"]["status"] == "skipped" and ideas["hi"].get("ret") is None)
        # records from before this check (Dec 17, 2026)
        put = [{"action": "buy", "type": "P", "strike": 33, "expiry": "2026-12-18", "qty": 1},
               {"action": "sell", "type": "P", "strike": 30, "expiry": "2026-12-18", "qty": 1}]
        rec = {"nke": {"id": "nke", "ticker": "NKE", "status": "closed", "closed": "2026-12-21", "entry": 0.81, "value": 1.34, "ret": 0.654,
                       "entry_note": "Pay no more than 1.00.", "legs": put, "marks": [["2026-12-17", 0.66], ["2026-12-18", 1.22], ["2026-12-21", 1.34]]},
               "mu": {"id": "mu", "ticker": "MU", "status": "closed", "entry": 20.75, "ret": -1.0, "entry_note": "Pay no more than 18.00.",
                      "legs": put, "marks": []}}
        bh = {"NKE": {"d": ["2026-12-17", "2026-12-18", "2026-12-21"], "c": [34.01, 31.75, 32.365]}}
        op.track([], rec, date(2026, 12, 22), False, bh)
        check("expiry: settled at the close on the expiry day", rec["nke"]["value"] == 1.25 and rec["nke"]["ret"] == 0.543, f"{rec['nke']['value']} {rec['nke']['ret']}")
        check("limit: old entry above the limit is skipped", rec["mu"]["status"] == "skipped" and rec["mu"]["ret"] is None)
        rec["nke"].pop("settled_at")
        rec["nke"]["value"] = 9
        op.track([], rec, date(2026, 12, 22), False, {})
        check("expiry: no close found, so no change", rec["nke"]["value"] == 9)
    finally:
        src.cboe_options, src.yahoo_daily = old


def test_sec_dates():
    class R:
        def __init__(self, j): self.j = j
        def json(self): return self.j
    sub = {"filings": {"recent": {"form": ["8-K", "10-Q", "8-K", "8-K", "8-K"], "items": ["2.02,9.01", "", "5.02", "2.02", "2.02,7.01"],
                                  "filingDate": ["2026-10-07", "2026-10-08", "2026-09-01", "2026-07-01", "2026-06-10"]}}}
    old = src.get, dict(src.CONTACT)
    src.CONTACT["email"] = "a@b.c"
    src.get = lambda url, s, **k: R({"0": {"cik_str": 16918, "ticker": "TST-A"}}) if "tickers" in url else R(sub)
    try:
        got = [d.isoformat() for d in src.sec_report_dates("TST.A")]
        check("SEC report dates: 8-K item 2.02 only, early result dropped", got == ["2026-07-01", "2026-10-07"], f"{got}")
        check("SEC report dates: unknown ticker", src.sec_report_dates("NOPE") == [])
    finally:
        src.get = old[0]
        src.CONTACT.update(old[1])


if __name__ == "__main__":
    src.time_left = lambda: 999
    test_market_dist()
    test_fair_price_and_costs()
    test_blend()
    test_kelly_and_wilson()
    test_paper(test_event_move_and_scan())
    test_tracker()
    test_limit_and_expiry()
    test_sec_dates()
    print("all option checks passed")
