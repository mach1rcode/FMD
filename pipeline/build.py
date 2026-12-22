"""FMD data build. Runs in GitHub Actions about every 15 minutes.

Reads the previous data (the 'data' branch) from --prev, refreshes each part on its own
schedule, sends due push alerts, and writes the new data to --out.

  market.json   quotes, technicals, sectors, cross-asset, VIX curve, dealer gamma
  rates.json    Treasury yield curve, spreads, Fed funds and projections
  macro.json    FRED macro series
  calendar.json economic releases, Fed, earnings, expiries, auctions, holidays (+ calendar.ics)
  breadth.json  S&P 500 breadth
  news.json     Yahoo Finance and Hacker News headlines
  briefs/       morning brief index and per-day files
  status.json   what ran, which sources worked, alert log
  state/        caches for the next run
"""
from __future__ import annotations

import argparse
import gzip
import os
import json
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path

import sources as src

ROOT = Path(__file__).resolve().parent.parent


def jload(path: Path, default=None):
    try:
        if path.suffix == ".gz":
            return json.loads(gzip.decompress(path.read_bytes()))
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def jsave(path: Path, obj, gz=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False, default=str)
    if gz:
        path.write_bytes(gzip.compress(data.encode()))
    else:
        path.write_text(data, encoding="utf-8")


def clean(o):
    """Replace NaN/inf with None so the JSON is valid."""
    if isinstance(o, float):
        return o if o == o and abs(o) != float("inf") else None
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [clean(v) for v in o]
    return o


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev", default="prev")
    ap.add_argument("--out", default="out")
    ap.add_argument("--force", default="", help="comma list of parts to refresh now (or 'all')")
    a = ap.parse_args()
    prev_dir, out = Path(a.prev), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    force = set(a.force.split(",")) if a.force else set()
    t_start = time.time()
    src.DEADLINE["t"] = t_start + 11 * 60     # the job must publish well inside its time limit
    src.LOG_T0[0] = t_start
    now = src.now_et()
    settings = jload(ROOT / "config" / "settings.json", {})
    prefs = jload(ROOT / "config" / "alerts.json", {})
    state = jload(prev_dir / "state" / "state.json", {}) or {}
    src.PROXY["url"] = os.environ.get("PRICE_PROXY_URL", "").strip() or settings.get("price_proxy", "")
    src.RELAY["url"] = os.environ.get("RELAY_URL", "").strip() or settings.get("relay", "")
    src.RELAY["key"] = os.environ.get("RELAY_KEY", "").strip()
    src.CONTACT["email"] = settings.get("contact_email", "")
    fetched = state.setdefault("fetched", {})
    report = {"started": now.isoformat(), "parts": {}}
    report["relay"] = src.relay_check()
    src.log(f"relay: {report['relay']}")

    prev = {n: jload(prev_dir / f"{n}.json") for n in ("market", "rates", "macro", "calendar", "breadth", "news")}
    if prev["market"] is not None:
        prev["market"]["_hist"] = jload(prev_dir / "state" / "market_hist.json.gz", {})
    if prev["calendar"] is not None:
        cache = jload(prev_dir / "state" / "calendar_cache.json", {}) or {}
        prev["calendar"]["_live"] = cache.get("live", {})
        prev["calendar"]["_earnings"] = cache.get("earnings", [])

    seed = jload(ROOT / "config" / "calendar_seed.json", {})
    import calendar_build
    hol = calendar_build.holidays(seed)
    trading = now.weekday() < 5 and now.date().isoformat() not in hol
    hm = now.hour * 60 + now.minute

    def age_h(name):
        t = fetched.get(name)
        return (time.time() - t) / 3600 if t else 1e9

    def due(name, hours):
        return "all" in force or name in force or age_h(name) >= hours

    def run(name, fn):
        t0 = time.time()
        src.log(f"start {name} (time left {src.time_left():.0f}s)")
        try:
            res = fn()
            src.log(f"done {name} in {time.time() - t0:.1f}s")
            fetched[name] = time.time()
            report["parts"][name] = {"ok": True, "secs": round(time.time() - t0, 1)}
            return res
        except Exception as e:
            src.log(f"FAILED {name}: {type(e).__name__}: {e}")
            report["parts"][name] = {"ok": False, "secs": round(time.time() - t0, 1),
                                     "error": f"{type(e).__name__}: {e}"[:300], "trace": traceback.format_exc()[-1200:]}
            return None

    new = dict(prev)

    # ---------------- probes: which data routes work from this runner (every 6 hours)
    if due("probes", 6) or "probes" in force or (src.RELAY["ok"] and "relay_probe" not in (state.get("probes") or {})):
        pr = run("probes", src.probes)
        if pr:
            state["probes"] = pr
    report["probes"] = state.get("probes")

    # ---------------- market (every run in the extended session; hourly otherwise)
    import market
    session = trading and 4 * 60 <= hm <= 20 * 60 + 15
    if due("market", 0.2 if session else 1.0) or prev["market"] is None:
        last_h = fetched.get("market_hist", 0)
        close_mark = now.replace(hour=16, minute=20, second=0, microsecond=0).timestamp()
        need_hist = prev["market"] is None or due("market_hist", 10) or \
            (trading and now.timestamp() >= close_mark and last_h < close_mark)
        do_gex = (trading and 9 * 60 + 20 <= hm <= 16 * 60 + 30) or due("gex", 12) or "gex" in force
        m = run("market", lambda: market.build(prev["market"], need_hist, now, do_gex))
        if m:
            new["market"] = m
            if need_hist:
                fetched["market_hist"] = time.time()
            if do_gex and m.get("gex"):
                fetched["gex"] = time.time()

    # ---------------- rates and macro
    import macro
    fed_missing = not ((prev["rates"] or {}).get("fed") or {}).get("lower")
    if due("rates", 0 if (fed_missing and os.environ.get("FRED_API_KEY")) else 2) or prev["rates"] is None:
        r = run("rates", lambda: macro.build_rates(prev["rates"], now.date()))
        if r:
            new["rates"] = r
    release_window = trading and 8 * 60 + 25 <= hm <= 11 * 60 + 30
    macro_empty = not (prev["macro"] or {}).get("series")
    has_key = bool(os.environ.get("FRED_API_KEY", "").strip())
    if due("macro", 0.15 if release_window else (0 if macro_empty and has_key else 0.75 if macro_empty else 6)) \
            or prev["macro"] is None:
        mm = run("macro", lambda: macro.build_macro(prev["macro"]))
        if mm:
            new["macro"] = mm

    # ---------------- breadth (once a day after the close)
    import breadth
    bprev = prev["breadth"] or {}
    after_close = hm >= 16 * 60 + 40 or not trading
    last_session = now.date() if (trading and hm >= 16 * 60 + 40) else None
    need_b = prev["breadth"] is None or "breadth" in force or "all" in force or \
        (after_close and last_session and bprev.get("date") != last_session.isoformat() and age_h("breadth") > 0.7) or \
        age_h("breadth") > 30
    if need_b and src.time_left() < 300:
        report["parts"]["breadth"] = {"ok": False, "error": "skipped: not enough run time left"}
        need_b = False
    if need_b:
        def do_breadth():
            members, caps = breadth.universe(settings)
            if not members:
                raise RuntimeError("Sift member list not available")
            hist = jload(prev_dir / "state" / "breadth_hist.json.gz", {}) or {}
            got = breadth.refresh_history(members, hist, budget_s=max(60, min(420, src.time_left() - 200)))
            report["parts"].setdefault("breadth_info", {})["fetched"] = got
            keep = {m["t"] for m in members}
            hist = {k: v for k, v in hist.items() if k in keep}
            jsave(out / "state" / "breadth_hist.json.gz", hist, gz=True)
            res = breadth.compute(members, hist, caps) if got > 0.6 * len(members) or len(hist) > 0.6 * len(members) else None
            if not res:
                prev_rows = (bprev.get("h") if bprev.get("mode") == "snapshot" else None) or []
                res = breadth.snapshot(members, caps, prev_rows, budget_s=max(60, min(400, src.time_left() - 120)))
            if res:
                res["caps"] = {k: v for k, v in caps.items() if v}
            return res
        b = run("breadth", do_breadth)
        if b:
            new["breadth"] = b
    if not (out / "state" / "breadth_hist.json.gz").exists() and (prev_dir / "state" / "breadth_hist.json.gz").exists():
        (out / "state").mkdir(parents=True, exist_ok=True)
        (out / "state" / "breadth_hist.json.gz").write_bytes((prev_dir / "state" / "breadth_hist.json.gz").read_bytes())

    # ---------------- calendar
    caps = ((new.get("breadth") or {}).get("caps")) or {}
    if due("calendar", 1) or prev["calendar"] is None:
        live = due("calendar_live", 12) or prev["calendar"] is None
        earn = due("earnings", 6) or prev["calendar"] is None
        if earn and not caps:
            # Finnhub sends no company sizes, and breadth (which has them) does not run each time: get them from Sift
            caps = {k: v for k, v in breadth.universe(settings)[1].items() if v}
        c = run("calendar", lambda: calendar_build.build(prev["calendar"], now.date(), settings, caps, live, earn))
        if c:
            new["calendar"] = c
            if live:
                fetched["calendar_live"] = time.time()
            if earn:
                fetched["earnings"] = time.time()

    # ---------------- news
    import news
    if due("news", 0.15) or prev["news"] is None:
        n = run("news", lambda: news.build(prev["news"]))
        if n:
            new["news"] = n

    # ---------------- briefs
    import briefs
    idx = run("briefs", lambda: briefs.build(out)) or []
    latest = jload(out / "briefs" / f"{idx[0]['date']}.json") if idx else None

    # ---------------- options: quantitative pre-earnings scan, option search files, idea tracker
    import options
    prev_scan = jload(prev_dir / "options_scan.json")
    store = jload(prev_dir / "state" / "options_store.json", {}) or {}
    last_scan = fetched.get("options_scan", 0)
    mark_close = now.replace(hour=16, minute=35, second=0, microsecond=0).timestamp()
    mark_am = now.replace(hour=9, minute=50, second=0, microsecond=0).timestamp()
    need_scan = prev_scan is None or "options" in force or "all" in force or \
        (trading and now.timestamp() >= mark_close and last_scan < mark_close) or \
        (trading and mark_am <= now.timestamp() <= mark_am + 2.5 * 3600 and last_scan < mark_am) or \
        (prev_scan and not prev_scan.get("rows") and prev_scan.get("candidates") and due("options_scan", 1))
    scan = prev_scan
    ocf = options.conf(settings)
    paper = jload(prev_dir / "state" / "options_paper.json", {}) or {}
    bh_cache = {}

    def breadth_hist():
        if "v" not in bh_cache:
            bh_cache["v"] = jload(out / "state" / "breadth_hist.json.gz", {}) or \
                jload(prev_dir / "state" / "breadth_hist.json.gz", {}) or {}
        return bh_cache["v"]
    if need_scan and new.get("calendar") and src.time_left() > 240:
        sc = run("options_scan", lambda: options.scan(new["calendar"], now.date(), breadth_hist(), store, ocf))
        if sc:
            scan = sc
            run("options_paper_add", lambda: options.paper_add(sc, paper))
    if (need_scan or "options" in force) and src.time_left() > 120:
        run("options_paper", lambda: options.paper_settle(paper, now.date(), breadth_hist()))
    if scan:
        rec = run("options_record", lambda: options.record_stats(paper))
        if rec is not None:
            scan["record"] = rec
        jsave(out / "options_scan.json", clean(scan))
    jsave(out / "state" / "options_store.json", store)
    jsave(out / "state" / "options_paper.json", clean(paper))
    oidx = run("options_files", lambda: options.build_files(out)) or ([], None)
    ideas = jload(prev_dir / "options" / "ideas.json", {}) or {}
    ideas = {x["id"]: x for x in ideas.get("ideas", [])} if isinstance(ideas, dict) and "ideas" in ideas else {}
    price_now = (trading and 9 * 60 + 45 <= hm <= 16 * 60 + 30 and due("ideas_prices", 1)) or \
        (trading and hm >= 16 * 60 + 35 and age_h("ideas_prices") > 0.5 and
         datetime.fromtimestamp(fetched.get("ideas_prices", 0), src.ET).hour < 16) or "options" in force
    tr = run("ideas", lambda: options.track([x["date"] for x in oidx[0]], ideas, now.date(), price_now, breadth_hist()))
    if tr is not None:
        if price_now:
            fetched["ideas_prices"] = time.time()
        lst = sorted(tr.values(), key=lambda x: (x["status"] != "open", x["flagged"]), reverse=False)
        jsave(out / "options" / "ideas.json", clean({"updated": int(time.time()), "ideas": lst}))

    # ---------------- alerts
    import alerts
    sent = run("alerts", lambda: alerts.run(now, new.get("calendar"), new.get("market"), new.get("macro"),
                                            prev.get("macro"), latest, prefs, settings, state, oidx[1]))

    # ---------------- write
    if new.get("market"):
        hist = new["market"].pop("_hist", None)
        if hist:
            jsave(out / "state" / "market_hist.json.gz", hist, gz=True)
    if new.get("calendar"):
        cal = dict(new["calendar"])
        jsave(out / "state" / "calendar_cache.json", {"live": cal.pop("_live", {}), "earnings": cal.pop("_earnings", [])})
        new["calendar"] = cal
        try:
            (out / "calendar.ics").write_text(calendar_build.to_ics(cal), encoding="utf-8")
        except Exception as e:
            report["parts"]["ics"] = {"ok": False, "error": str(e)[:200]}
    for name in ("market", "rates", "macro", "calendar", "breadth", "news"):
        obj = new.get(name)
        if obj is not None:
            obj = clean(obj)
            obj.setdefault("updated", int(fetched.get(name, time.time())))
            if name == "breadth":
                obj.pop("caps", None)
            jsave(out / f"{name}.json", obj)
    report["finished"] = src.now_et().isoformat()
    report["secs"] = round(time.time() - t_start, 1)
    report["sources"] = src.STATUS
    report["fetched"] = {k: datetime.fromtimestamp(v, src.ET).isoformat(timespec="minutes") for k, v in fetched.items()}
    report["alerts"] = {"targets": state.get("alerts", {}).get("targets", []),
                        "log": state.get("alerts", {}).get("log", [])[-25:],
                        "sent_this_run": [m["id"] for m in (sent or [])]}
    report["calendar_sources"] = (new.get("calendar") or {}).get("sources")
    jsave(out / "status.json", clean(report))
    jsave(out / "state" / "state.json", clean(state))
    print(json.dumps({k: v for k, v in report.items() if k in ("parts", "secs", "sources")}, indent=1)[:4000])


if __name__ == "__main__":
    main()
