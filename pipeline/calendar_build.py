"""Calendar of market events: economic releases, Fed, earnings, expiries, auctions, holidays."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import sources as src

ROOT = Path(__file__).resolve().parent.parent
HOL_2026 = ["2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03",
            "2026-09-07", "2026-11-26", "2026-12-25"]

BLS_MAP = [  # (pattern, title format, importance)
    (r"^Employment Situation for (\w+)", "Jobs report ({m})", 3),
    (r"^Consumer Price Index for (\w+)", "CPI ({m})", 3),
    (r"^Producer Price Index for (\w+)", "PPI ({m})", 2),
    (r"^Job Openings and Labor Turnover Survey for (\w+)", "JOLTS job openings ({m})", 2),
    (r"^Employment Cost Index for (\w+) Quarter", "Employment Cost Index ({q})", 2),
    (r"^U\.S\. Import and Export Price Indexes for (\w+)", "Import prices ({m})", 1),
]
QMAP = {"First": "Q1", "Second": "Q2", "Third": "Q3", "Fourth": "Q4"}


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


def norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", t.lower())


def load_seed():
    return json.loads((ROOT / "config" / "calendar_seed.json").read_text())


def holidays(seed) -> set[str]:
    return set(HOL_2026) | {h["date"] for h in seed.get("holidays", [])}


def is_bday(d: date, hol: set[str]) -> bool:
    return d.weekday() < 5 and d.isoformat() not in hol


def prev_bday(d: date, hol) -> date:
    while not is_bday(d, hol):
        d -= timedelta(days=1)
    return d


def next_bday(d: date, hol) -> date:
    while not is_bday(d, hol):
        d += timedelta(days=1)
    return d


def third_friday(y: int, m: int) -> date:
    d = date(y, m, 1)
    d += timedelta(days=(4 - d.weekday()) % 7)
    return d + timedelta(days=14)


def expiries(start: date, months: int, hol) -> list[dict]:
    out = []
    y, m = start.year, start.month
    for _ in range(months):
        tf = third_friday(y, m)
        opex = prev_bday(tf, hol)
        quad = m in (3, 6, 9, 12)
        out.append({"date": opex.isoformat(), "time": None, "cat": "options", "imp": 2,
                    "title": "Quad witching (stock, index options and futures expire)" if quad else "Monthly options expiration",
                    "src": "rule"})
        if quad:
            out.append({"date": opex.isoformat(), "time": "16:00", "cat": "options", "imp": 1,
                        "title": "S&P index rebalance (effective after the close)", "src": "rule"})
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        ntf = prev_bday(third_friday(ny, nm), hol)
        vx = prev_bday(ntf - timedelta(days=30), hol)
        out.append({"date": vx.isoformat(), "time": "09:00", "cat": "options", "imp": 1,
                    "title": "VIX options and futures expiration", "src": "rule"})
        y, m = ny, nm
    return out


def rule_events(start: date, end: date, hol) -> list[dict]:
    out = []
    d = start
    while d <= end:
        if d.weekday() == 3:  # Thursday claims
            day = d if is_bday(d, hol) else d - timedelta(days=1)
            out.append({"date": day.isoformat(), "time": "08:30", "cat": "econ", "imp": 1,
                        "title": "Initial jobless claims", "src": "rule"})
        if d.day == 1:
            b1 = next_bday(d, hol)
            out.append({"date": b1.isoformat(), "time": "10:00", "cat": "econ", "imp": 2,
                        "title": "ISM manufacturing PMI", "src": "rule"})
            b = b1
            for _ in range(2):
                b = next_bday(b + timedelta(days=1), hol)
            out.append({"date": b.isoformat(), "time": "10:00", "cat": "econ", "imp": 2,
                        "title": "ISM services PMI", "src": "rule"})
        nd = d + timedelta(days=1)
        if nd.month != d.month and d.month in (3, 6, 9, 12):
            qe = prev_bday(d, hol)
            out.append({"date": qe.isoformat(), "time": None, "cat": "market", "imp": 1,
                        "title": "Quarter end (rebalancing flows)", "src": "rule"})
        d = nd
    return out


def bls_events(contact: str):
    rows = src.bls_ics(contact)
    if not rows:
        return None
    out = []
    for r in rows:
        for pat, fmt, imp in BLS_MAP:
            m = re.match(pat, r["summary"])
            if m:
                word = m.group(1)
                title = fmt.format(m=word[:3], q=QMAP.get(word, word))
                out.append({"date": r["date"], "time": r["time"] or "08:30", "cat": "econ", "imp": imp,
                            "title": title, "src": "BLS"})
                break
    return out


def fed_events():
    rows = src.fed_calendar()
    if not rows:
        return None
    out = []
    for r in rows:
        if r["unscheduled"]:
            continue
        out.append({"date": r["date"], "time": "14:00", "cat": "fed", "imp": 3,
                    "title": "FOMC decision" + (" + projections (SEP)" if r["sep"] else ""), "src": "Federal Reserve"})
        out.append({"date": r["date"], "time": "14:30", "cat": "fed", "imp": 2,
                    "title": "Fed Chair press conference", "src": "Federal Reserve"})
    return out


def auction_events():
    rows = src.treasury_auctions()
    if rows is None:
        return None
    out = []
    for r in rows:
        term = r["term"].replace("-Year", "-yr").replace("-Month", "-mo")
        kind = "TIPS" if r["tips"] else ("bond" if r["type"] == "Bond" else "note")
        imp = 2 if r["term"].startswith(("10-Year", "30-Year", "20-Year")) and not r["tips"] else 1
        title = f"{term} {kind} auction" + (" (reopening)" if r["reopening"] else "")
        if r.get("amount"):
            title += f" ${r['amount'] / 1e9:.0f}B"
        out.append({"date": r["date"], "time": "13:00", "cat": "treasury", "imp": imp, "title": title,
                    "src": "TreasuryDirect"})
    return out


def earnings_events(start: date, days: int, mcaps: dict, settings: dict, prev_rows):
    key = set(settings.get("key_earnings", []))
    min_cap = settings.get("earnings_min_market_cap_billions", 10) * 1e9
    rows, source = [], None
    fin = src.finnhub_earnings(start, start + timedelta(days=days))
    if fin:
        rows, source = fin, "Finnhub"
    else:
        ok_days = 0
        for i in range(days + 1):
            d = start + timedelta(days=i)
            if d.weekday() >= 5:
                continue
            r = src.nasdaq_earnings(d)
            if r is None:
                if ok_days == 0 and i > 3:
                    break       # source is refusing; stop early
                continue
            ok_days += 1
            for x in r:
                x["date"] = d.isoformat()
            rows += r
        if rows:
            source = "Nasdaq"
    if not rows:
        return None, None
    out = []
    for x in rows:
        sym = x["symbol"].replace("/", ".")
        cap = mcaps.get(sym) or x.get("mcap")
        is_key = sym in key
        if not is_key and (not cap or cap < min_cap):
            continue
        imp = 3 if (is_key or (cap or 0) >= 300e9) else 2 if (cap or 0) >= 50e9 else 1
        when = {"bmo": "before the open", "amc": "after the close"}.get(x.get("when"), "time not set")
        ev = {"date": x["date"], "time": "07:00" if x.get("when") == "bmo" else "16:05" if x.get("when") == "amc" else None,
              "cat": "earnings", "imp": imp, "title": f"{sym} earnings", "symbol": sym, "name": x.get("name") or "",
              "when": x.get("when") or "", "when_text": when, "src": source}
        if x.get("eps_est") is not None:
            ev["eps_est"] = x["eps_est"]
        if cap:
            ev["mcap"] = cap
        if x.get("fq"):
            ev["fq"] = x["fq"]
        out.append(ev)
    if not out and not mcaps:
        return None, None       # no company sizes, so the filter removed everything: keep the last list
    return out, source


def build(prev: dict | None, today: date, settings: dict, mcaps: dict, refresh_live: bool, refresh_earn: bool):
    prev = prev or {}
    seed = load_seed()
    hol = holidays(seed)
    start = today - timedelta(days=7)
    end = today + timedelta(days=150)
    status = dict(prev.get("sources") or {})
    events = [dict(e, _o=1) for e in seed["events"]]
    no_decision = {e["date"] for e in seed["events"] if "no policy decision" in e["title"]}

    live_cache = dict(prev.get("_live") or {})
    if refresh_live:
        b = bls_events(settings.get("contact_email", ""))
        if b:
            live_cache["bls"] = b
            status["bls"] = "live"
        f = fed_events()
        if f:
            live_cache["fed"] = f
            status["fed"] = "live"
        a = auction_events()
        if a is not None:
            live_cache["auctions"] = a
            status["treasury_auctions"] = "live"
    for k in ("bls", "fed", "auctions"):
        events += [dict(e, _o=0) for e in live_cache.get(k, []) if not (k == "fed" and e["date"] in no_decision)]
    events += [dict(e, _o=2) for e in expiries(today.replace(day=1), 6, hol)]
    events += [dict(e, _o=2) for e in rule_events(start, end, hol)]
    for h in seed.get("holidays", []):
        events.append({"date": h["date"], "time": None, "cat": "holiday", "imp": 2,
                       "title": f"Market closed: {h['name']}", "src": "NYSE", "_o": 1})
    for h in seed.get("early_closes", []):
        events.append({"date": h["date"], "time": "13:00", "cat": "holiday", "imp": 2, "title": h["name"],
                       "src": "NYSE", "_o": 1})

    earn = prev.get("_earnings") or []
    if refresh_earn:
        e, source = earnings_events(today, settings.get("earnings_days_ahead", 21), mcaps, settings, earn)
        if e is not None:
            earn = e
            status["earnings"] = source
        else:
            status["earnings"] = "unavailable (kept last list)" if earn else "unavailable"
    # keep past 5 days of earnings plus the new window
    earn = [x for x in earn if x["date"] >= (today - timedelta(days=5)).isoformat()]
    events += [dict(e, _o=0) for e in earn]

    # dedupe: live sources win over seed and rules; key = date + normalized title
    best = {}
    for e in events:
        if not (start.isoformat() <= e["date"] <= end.isoformat()):
            continue
        k = (e["date"], norm_title(e["title"]))
        if k not in best or e.get("_o", 1) < best[k].get("_o", 1):
            best[k] = e
    # when the Fed page is live, drop seed FOMC dates it does not list (meeting moved)
    if live_cache.get("fed"):
        live_dates = {e["date"] for e in live_cache["fed"]}
        yrs = {d[:4] for d in live_dates}
        for k in list(best):
            e = best[k]
            if e["cat"] == "fed" and e.get("_o") == 1 and e["date"][:4] in yrs and e["date"] not in live_dates \
                    and e["title"].startswith(("FOMC decision", "Fed Chair press")):
                del best[k]
    out = sorted(best.values(), key=lambda e: (e["date"], e.get("time") or "99:99", -e["imp"], e["title"]))
    for e in out:
        e.pop("_o", None)
        e["id"] = slug(f"{e['date']}-{e['title']}")
        if e["date"] in hol and e["cat"] not in ("holiday",):
            e["market_closed"] = True
    return {"updated": int(src.now_et().timestamp()), "events": out, "holidays": sorted(hol),
            "early_closes": [h["date"] for h in seed.get("early_closes", [])],
            "sources": status, "_live": live_cache, "_earnings": earn}


def to_ics(cal: dict, min_imp: int = 2) -> str:
    """Calendar feed for the phone's Calendar app (alerts 15 min before timed events)."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//FMD//Market events//EN", "CALSCALE:GREGORIAN",
             "X-WR-CALNAME:FMD market events", "X-WR-TIMEZONE:America/New_York",
             "REFRESH-INTERVAL;VALUE=DURATION:PT6H", "X-PUBLISHED-TTL:PT6H"]
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    for e in cal["events"]:
        if e["imp"] < min_imp:
            continue
        d = e["date"].replace("-", "")
        lines += ["BEGIN:VEVENT", f"UID:{e['id']}@fmd", f"DTSTAMP:{stamp}"]
        if e.get("time"):
            hh, mm = e["time"].split(":")
            lines.append(f"DTSTART;TZID=America/New_York:{d}T{hh}{mm}00")
            lines.append("DURATION:PT30M")
        else:
            lines.append(f"DTSTART;VALUE=DATE:{d}")
        title = e["title"] + (f" ({e['when_text']})" if e.get("cat") == "earnings" and e.get("when") else "")
        lines.append("SUMMARY:" + title.replace(",", "\\,"))
        lines.append(f"CATEGORIES:{e['cat']}")
        if e.get("time") and e["imp"] >= 3:
            lines += ["BEGIN:VALARM", "TRIGGER:-PT15M", "ACTION:DISPLAY", "DESCRIPTION:" + title.replace(",", "\\,"),
                      "END:VALARM"]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"
