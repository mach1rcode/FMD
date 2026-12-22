"""Checks for the calendar rules (expiries, holidays, dedupe) and the brief parser."""
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import briefs  # noqa: E402
import calendar_build as cb  # noqa: E402

seed = cb.load_seed()
hol = cb.holidays(seed)
ex = {(e["date"], e["title"][:5]) for e in cb.expiries(date(2026, 12, 1), 6, hol)}
assert ("2026-12-18", "Quad ") in ex                 # Dec 2026 quad witching
assert ("2026-12-16", "VIX o") in ex                 # Dec 2026 VIX expiry (Wed)
assert ("2027-01-15", "Month") in ex and ("2027-01-20", "VIX o") in ex
assert ("2027-04-16", "Month") in ex and ("2027-04-21", "VIX o") in ex
assert "2027-03-26" in hol and "2026-12-25" in hol
rules = cb.rule_events(date(2026, 12, 28), date(2027, 1, 10), hol)
assert any(e["date"] == "2027-01-04" and e["title"].startswith("ISM manufacturing") for e in rules)
assert any(e["date"] == "2027-01-06" and e["title"].startswith("ISM services") for e in rules)
assert any(e["date"] == "2026-12-31" and e["title"].startswith("Initial jobless") for e in rules)
# FOMC Oct 2027 has no decision
assert not any(e["date"] == "2027-10-27" and e["title"].startswith("FOMC decision") for e in seed["events"])
# brief parser on a saved brief
html = (ROOT / "briefs" / "2026-12-16.html").read_text()
b = briefs.parse_html(html, "2026-12-16")
assert b["regime"]["score"] == -9 and len(b["top3"]) == 3 and b["levels"]["SPX"]["support"][0] == 6882
assert {"side": "bear", "asset": "SPX", "op": "<", "level": 6882.0} in b["triggers"]
# earnings from Finnhub have no company size: use the Sift sizes, and never replace the list when there are none
old = cb.src.finnhub_earnings
cb.src.finnhub_earnings = lambda a, b: [{"date": "2027-01-06", "symbol": s, "when": "bmo", "mcap": None} for s in ("STZ", "TINY")]
try:
    got, source = cb.earnings_events(date(2026, 12, 22), 21, {"STZ": 25e9, "TINY": 1e9}, {}, [])
    assert [e["symbol"] for e in got] == ["STZ"] and source == "Finnhub"
    assert cb.earnings_events(date(2026, 12, 22), 21, {}, {}, []) == (None, None)
finally:
    cb.src.finnhub_earnings = old
print("calendar ok")
