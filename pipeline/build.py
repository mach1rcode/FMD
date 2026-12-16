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
    src.DEADLINE["t"] = t_start + 13 * 60     # the job must publish well inside its 25-minute limit
    now = src.now_et()
    settings = jload(ROOT / "config" / "settings.json", {})
    prefs = jload(ROOT / "config" / "alerts.json", {})
    state = jload(prev_dir / "state" / "state.json", {}) or {}
    fetched = state.setdefault("fetched", {})
    report = {"started": now.isoformat(), "parts": {}}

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
        try:
            res = fn()
            fetched[name] = time.time()
            report["parts"][name] = {"ok": True, "secs": round(time.time() - t0, 1)}
            return res
        except Exception as e:
            report["parts"][name] = {"ok": False, "secs": round(time.time() - t0, 1),
                                     "error": f"{type(e).__name__}: {e}"[:300], "trace": traceback.format_exc()[-1200:]}
            return None

    new = dict(prev)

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
    if due("rates", 2) or prev["rates"] is None:
        r = run("rates", lambda: macro.build_rates(prev["rates"], now.date()))
        if r:
            new["rates"] = r
    release_window = trading and 8 * 60 + 25 <= hm <= 11 * 60 + 30
    if due("macro", 0.15 if release_window else 6) or prev["macro"] is None:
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
            res = breadth.compute(members, hist, caps)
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

    # ---------------- alerts
    import alerts
    sent = run("alerts", lambda: alerts.run(now, new.get("calendar"), new.get("market"), new.get("macro"),
                                            prev.get("macro"), latest, prefs, settings, state))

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
