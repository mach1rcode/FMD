"""Web push alerts to the FMD app on the phone's Home Screen.

The phone makes its own VAPID key pair and push subscription, and shows an "alert code".
That code is saved once as the repository secret PUSH_CONFIG (PUSH_CONFIG_2, _3 for more devices).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import datetime, timedelta

import sources as src

RESULT_SERIES = {
    "CPIAUCNS": "CPI", "CPILFENS": "Core CPI", "CPILFESL": "Core CPI m/m", "CPIAUCSL": "CPI m/m",
    "PAYEMS": "Payrolls", "UNRATE": "Unemployment", "PCEPILFE": "Core PCE", "PCEPI": "PCE",
    "A191RL1Q225SBEA": "GDP",
}


def _b64d(s: str) -> bytes:
    s = s.strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def load_targets():
    out = []
    for name in ("PUSH_CONFIG", "PUSH_CONFIG_2", "PUSH_CONFIG_3"):
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            if raw.startswith("FMD1:"):
                raw = _b64d(raw[5:]).decode()
            cfg = json.loads(raw)
            sub, vap = cfg["sub"], cfg["vapid"]
            assert sub["endpoint"].startswith("https://") and vap["d"]
            cfg["_name"] = name
            cfg["_id"] = hashlib.sha1(sub["endpoint"].encode()).hexdigest()[:10]
            out.append(cfg)
        except Exception as e:  # bad paste
            src.note("push", False, f"{name}: cannot read the alert code ({type(e).__name__})")
    return out


def _hm(s: str):
    h, m = s.split(":")
    return int(h), int(m)


def _in_window(now: datetime, start: str, minutes: int):
    h, m = _hm(start)
    t0 = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t0 <= now <= t0 + timedelta(minutes=minutes)


def _quiet(now: datetime, prefs: dict):
    qs, qe = _hm(prefs.get("quiet_start", "22:00")), _hm(prefs.get("quiet_end", "06:30"))
    t = (now.hour, now.minute)
    return t >= qs or t < qe


def _ev_dt(e):
    if not e.get("time"):
        return None
    h, m = _hm(e["time"])
    d = datetime.fromisoformat(e["date"])
    return d.replace(hour=h, minute=m, tzinfo=src.ET)


def _earn_ok(e, prefs, settings):
    ep = prefs.get("earnings") or {}
    sym = e.get("symbol")
    if sym in (ep.get("extra_tickers") or []):
        return True
    if ep.get("key_list", True) and sym in set(settings.get("key_earnings", [])):
        return True
    return (e.get("mcap") or 0) >= ep.get("min_market_cap_billions", 300) * 1e9


def _line(e):
    t = e.get("time")
    if e["cat"] == "earnings":
        return f"{e['symbol']} {'(pre-mkt)' if e.get('when') == 'bmo' else '(after close)' if e.get('when') == 'amc' else ''}".strip()
    if t:
        h, m = _hm(t)
        ap = "am" if h < 12 else "pm"
        return f"{e['title']} {h % 12 or 12}:{m:02d}{ap}"
    return e["title"]


def _fmt_num(v, unit=""):
    if v is None:
        return "n/a"
    return f"{v:+.1f}{unit}" if unit in ("k",) else f"{v:.1f}{unit}"


def plan(now, cal, market, macro_new, macro_prev, brief, prefs, settings, sent, opt=None):
    """Return the list of messages due now (not yet sent)."""
    msgs = []
    events = cal.get("events", []) if cal else []
    hol = set(cal.get("holidays", [])) if cal else set()
    today = now.date()
    trading = today.weekday() < 5 and today.isoformat() not in hol
    min_imp = prefs.get("digest_min_importance", 2)

    def pick(day):
        out = []
        for e in events:
            if e["date"] != day.isoformat():
                continue
            if e["cat"] == "earnings":
                if _earn_ok(e, prefs, settings):
                    out.append(e)
            elif e["imp"] >= min_imp and e["cat"] != "options" or (e["cat"] == "options" and e["imp"] >= 2):
                out.append(e)
        return out

    if _quiet(now, prefs):
        return msgs
    # evening digest (Sun-Thu) for tomorrow
    tom = today + timedelta(days=1)
    if now.weekday() in (6, 0, 1, 2, 3) and _in_window(now, prefs.get("evening_digest", "20:00"), 90):
        evs = pick(tom)
        closed = [e for e in evs if e["cat"] == "holiday" and e["title"].startswith("Market closed")]
        econ = [e for e in evs if e["cat"] not in ("earnings", "holiday")]
        earn = [e for e in evs if e["cat"] == "earnings"]
        if closed:
            body = closed[0]["title"] + "."
        else:
            parts = [_line(e) for e in econ[:6]]
            if earn:
                parts.append("Earnings: " + ", ".join(_line(e) for e in earn[:8]))
            body = " · ".join(parts)
        if body:
            msgs.append({"id": f"eve-{tom}", "title": f"Tomorrow ({tom.strftime('%a %b')} {tom.day})", "body": body,
                         "url": "./#calendar"})
    # morning digest (trading days)
    if trading and _in_window(now, prefs.get("morning_digest", "07:35"), 80):
        evs = [e for e in pick(today) if e["cat"] != "holiday" or "close" in e["title"].lower()]
        parts = []
        if brief and brief.get("date") == today.isoformat():
            reg = brief.get("regime") or {}
            sc = reg.get("score")
            parts.append(f"Brief: {reg.get('label', '')}" + (f" (score {sc:+g})" if isinstance(sc, (int, float)) else ""))
        econ = [e for e in evs if e["cat"] != "earnings"]
        earn = [e for e in evs if e["cat"] == "earnings"]
        if econ:
            parts.append(" · ".join(_line(e) for e in econ[:6]))
        if earn:
            parts.append("Earnings: " + ", ".join(_line(e) for e in earn[:8]))
        em = ((market or {}).get("vol") or {}).get("expected_move")
        if em and parts:
            parts.append(f"SPX expected move ±{em['pct']}% ({em['lo']:,.0f}–{em['hi']:,.0f})")
        if parts:
            msgs.append({"id": f"am-{today}", "title": f"Today ({today.strftime('%a %b')} {today.day})",
                         "body": "\n".join(parts), "url": "./#home"})
    # option search published today
    if opt and opt.get("date") == today.isoformat() and prefs.get("option_search", True):
        ideas = opt.get("ideas") or []
        top = " · ".join(f"{i.get('ticker', '')} {i.get('structure', '')}".strip() for i in ideas[:3])
        msgs.append({"id": f"opt-{today}", "title": f"Option search ({len(ideas)} idea{'s' if len(ideas) != 1 else ''})",
                     "body": top or (opt.get("summary") or "No trade passed the rules today."), "url": "./#options"})
    # soon alerts
    if prefs.get("soon_alerts", True):
        lead = prefs.get("soon_minutes", 30)
        for e in events:
            if e["date"] != today.isoformat() or e.get("market_closed"):
                continue
            if e["cat"] == "earnings":
                if not (_earn_ok(e, prefs, settings) and e.get("when") == "amc"):
                    continue
            elif e["imp"] < prefs.get("soon_min_importance", 3):
                continue
            t = _ev_dt(e)
            if not t:
                continue
            mins = (t - now).total_seconds() / 60
            if -5 <= mins <= lead + 25:
                when = "now" if mins <= 1 else f"in {int(round(mins))} min"
                title = f"{e['symbol']} reports after the close" if e["cat"] == "earnings" else e["title"]
                msgs.append({"id": f"soon-{e['id']}", "title": title,
                             "body": f"{_line(e)} — {when}." + (f" EPS est. {e['eps_est']}" if e.get("eps_est") else ""),
                             "url": "./#calendar"})
    # release results from FRED
    if prefs.get("release_results", True) and macro_new and macro_prev:
        old = {s["id"]: s for s in macro_prev.get("series", [])}
        new = {s["id"]: s for s in macro_new.get("series", [])}
        fresh = {k for k in RESULT_SERIES if k in new and k in old and new[k]["date"] > old[k]["date"]}
        groups = [("cpi", ["CPIAUCNS", "CPILFENS", "CPILFESL"], "CPI"),
                  ("jobs", ["PAYEMS", "UNRATE"], "Jobs report"),
                  ("pce", ["PCEPILFE", "PCEPI"], "PCE inflation"), ("gdp", ["A191RL1Q225SBEA"], "GDP")]
        for gid, ids, name in groups:
            hit = [i for i in ids if i in fresh]
            if not hit:
                continue
            parts = []
            for i in ids:
                s = new.get(i)
                if not s:
                    continue
                if i == "PAYEMS":
                    parts.append(f"Payrolls {s['value']:+.0f}k (prior {s['prior']:+.0f}k)")
                elif i == "UNRATE":
                    parts.append(f"Unemployment {s['value']:.1f}% (prior {s['prior']:.1f}%)")
                elif i == "A191RL1Q225SBEA":
                    parts.append(f"Real GDP {s['value']:.1f}% annual rate (prior {s['prior']:.1f}%)")
                elif i in ("CPILFESL",):
                    parts.append(f"Core m/m {s['value']:.2f}%")
                else:
                    parts.append(f"{RESULT_SERIES[i]} {s['value']:.1f}% y/y (prior {s['prior']:.1f}%)")
            ref = datetime.fromisoformat(new[hit[0]]["date"]).strftime("%b %Y")
            msgs.append({"id": f"res-{gid}-{new[hit[0]]['date']}", "title": f"{name} ({ref}) is out",
                         "body": " · ".join(parts), "url": "./#rates"})
    # market alerts, regular session only
    items = (market or {}).get("items") or {}
    if trading and (9, 30) <= (now.hour, now.minute) <= (16, 15):
        def px(k):
            return ((items.get(k) or {}).get("q") or {}).get("price")
        if prefs.get("brief_triggers", True) and brief and brief.get("date") == today.isoformat():
            for tr in brief.get("triggers") or []:
                k = tr.get("asset")
                p = (market.get("vol") or {}).get("vix_vix3m") if k == "VIXR" else px(k)
                if p is None:
                    continue
                hit = p > tr["level"] if tr["op"] == ">" else p < tr["level"]
                if hit:
                    side = "Bullish" if tr["side"] == "bull" else "Bearish"
                    msgs.append({"id": f"trig-{today}-{tr['side']}-{k}-{tr['level']}",
                                 "title": f"{side} trigger: {k} {tr['op']} {tr['level']:,g}",
                                 "body": f"{k} is at {p:,.2f}. The brief's trigger is on a close.", "url": "./#brief"})
        vq = (items.get("VIX") or {}).get("q") or {}
        for lvl in prefs.get("vix_levels", []):
            if vq.get("price") and vq.get("prev"):
                if vq["prev"] < lvl <= vq["price"]:
                    msgs.append({"id": f"vix-up-{lvl}-{today}", "title": f"VIX above {lvl}",
                                 "body": f"VIX {vq['price']:.2f} (prior close {vq['prev']:.2f}).", "url": "./#markets"})
                if vq["prev"] >= lvl > vq["price"]:
                    msgs.append({"id": f"vix-dn-{lvl}-{today}", "title": f"VIX below {lvl}",
                                 "body": f"VIX {vq['price']:.2f} (prior close {vq['prev']:.2f}).", "url": "./#markets"})
        sp = items.get("SPX") or {}
        mv = prefs.get("spx_move_pct", 2.0)
        if sp.get("pct") is not None and abs(sp["pct"]) * 100 >= mv:
            d = "up" if sp["pct"] > 0 else "down"
            msgs.append({"id": f"spx-{d}-{today}", "title": f"S&P 500 {d} {abs(sp['pct']) * 100:.1f}%",
                         "body": f"S&P 500 at {sp['q']['price']:,.2f}.", "url": "./#markets"})
    return [m for m in msgs if m["id"] not in sent]


def send(targets, msgs, contact):
    from pywebpush import WebPushException, webpush
    results = []
    for t in targets:
        for m in msgs:
            payload = json.dumps({"title": m["title"], "body": m["body"], "tag": m["id"], "url": m.get("url", "./")})
            try:
                webpush(subscription_info=t["sub"], data=payload, vapid_private_key=t["vapid"]["d"],
                        vapid_claims={"sub": f"mailto:{contact}"}, ttl=6 * 3600, timeout=20,
                        headers={"Urgency": "high"})
                results.append((t["_id"], m["id"], "ok"))
                src.note("push", True)
            except WebPushException as e:
                code = getattr(e.response, "status_code", None)
                err = "subscription expired: turn alerts on again in the app" if code in (404, 410) else f"HTTP {code}"
                results.append((t["_id"], m["id"], err))
                src.note("push", False, err)
            except Exception as e:
                results.append((t["_id"], m["id"], type(e).__name__))
                src.note("push", False, type(e).__name__)
    return results


def run(now, cal, market, macro_new, macro_prev, brief, prefs, settings, state, opt=None):
    st = state.setdefault("alerts", {})
    sent = st.setdefault("sent", {})
    log = st.setdefault("log", [])
    targets = load_targets()
    msgs = []
    for t in targets:
        wid = f"welcome-{t['_id']}"
        if wid not in sent:
            msgs.append({"id": wid, "title": "FMD alerts are on",
                         "body": "You will get the evening and morning digests, alerts before major releases, "
                                 "release results and brief trigger crosses.", "url": "./"})
    msgs += plan(now, cal, market, macro_new, macro_prev, brief, prefs, settings, sent, opt)
    st["targets"] = [{"id": t["_id"], "device": t.get("device", ""), "secret": t["_name"],
                      "host": t["sub"]["endpoint"].split("/")[2]} for t in targets]
    if not msgs:
        return []
    if not targets:
        # no device yet: record what would have been sent, so the log shows the rules work
        for m in msgs:
            if not m["id"].startswith("welcome"):
                log.append({"ts": int(now.timestamp()), "id": m["id"], "title": m["title"], "body": m["body"],
                            "result": "no device set up"})
                sent[m["id"]] = int(now.timestamp())
    else:
        res = send(targets, msgs, settings.get("contact_email", "alerts@example.com"))
        for m in msgs:
            r = [x[2] for x in res if x[1] == m["id"]]
            ok = any(x == "ok" for x in r)
            log.append({"ts": int(now.timestamp()), "id": m["id"], "title": m["title"], "body": m["body"],
                        "result": "sent" if ok else (r[0] if r else "error")})
            sent[m["id"]] = int(now.timestamp())   # no retries: a late alert is worse than none
    cut = int((now - timedelta(days=10)).timestamp())
    st["sent"] = {k: v for k, v in sent.items() if v >= cut or k.startswith("welcome")}
    st["log"] = log[-60:]
    return msgs
