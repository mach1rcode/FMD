"""Headlines: Yahoo Finance RSS and the Hacker News front page."""
from __future__ import annotations

import sources as src

YAHOO_FEEDS = [
    # finance.yahoo.com/news/rssindex was retired (HTTP 404, Dec 2026); a second headline feed for the mega caps replaces it.
    "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA,AAPL,MSFT,AMZN,GOOGL,META,AVGO,TSLA&region=US&lang=en-US",
    "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC,%5EIXIC,%5EDJI,%5EVIX,SPY,QQQ&region=US&lang=en-US",
]


def build(prev: dict | None):
    prev = prev or {}
    seen, yahoo = set(), []
    for url in YAHOO_FEEDS:
        for x in src.rss(url, "yahoo_rss", 40):
            k = x["title"].lower()[:80]
            if k in seen:
                continue
            seen.add(k)
            x["source"] = x.get("source") or "Yahoo Finance"
            yahoo.append(x)
    yahoo.sort(key=lambda x: -(x.get("ts") or 0))
    hn = src.hn_front()
    return {"yahoo": yahoo[:60] or prev.get("yahoo", []), "hn": hn[:40] or prev.get("hn", []),
            "stale": {"yahoo": not yahoo, "hn": not hn}}
