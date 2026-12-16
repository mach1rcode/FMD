"""Morning Market Structure Brief: index, per-day JSON, and an HTML parser fallback."""
from __future__ import annotations

import html as H
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSET_KEYS = [("S&P 500", "SPX"), ("Nasdaq 100", "NDX"), ("SOXX", "SOXX"), ("Gold", "GOLD"), ("VIX", "VIX"),
              ("10-yr", "TNX"), ("DXY", "DXY"), ("HY", "HY"), ("Bitcoin", "BTC"), ("Russell", "RUT")]
TRIG_ASSETS = {"SPX": "SPX", "NDX": "NDX", "SOXX": "SOXX", "VIX": "VIX", "GOLD": "GOLD", "HY OAS": "HY", "HY": "HY",
               "VIX/VIX3M": "VIXR", "10Y": "TNX", "DXY": "DXY"}


def text(s: str) -> str:
    s = re.sub(r"<br\s*/?>", " ", s)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", H.unescape(s)).strip()


def nums(s: str):
    s = s.replace("−", "-").replace("–", " ").replace("—", " ")
    out = []
    for m in re.findall(r"-?\d[\d,]*\.?\d*", s):
        try:
            out.append(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


def asset_key(name: str):
    for pat, k in ASSET_KEYS:
        if name.lower().startswith(pat.lower()):
            return k
    return None


def parse_triggers(side: str, s: str):
    out = []
    s2 = s.replace("−", "-")
    for m in re.finditer(r"(SPX|NDX|SOXX|VIX/VIX3M|VIX|HY OAS|HY|[Gg]old|10Y|DXY)\s*(?:close\s*)?([<>])\s*\$?([\d,]+\.?\d*)", s2):
        a = m.group(1).upper()
        out.append({"side": side, "asset": TRIG_ASSETS.get(a, a), "op": m.group(2),
                    "level": float(m.group(3).replace(",", ""))})
    return out


def parse_html(src_html: str, day: str) -> dict:
    s = src_html
    out = {"date": day, "parsed_from_html": True}
    m = re.search(r"<h1[^>]*>(.*?)</h1>\s*<div[^>]*>(.*?)</div>", s, re.S)
    if m:
        out["asof"] = text(m.group(2))
    m = re.search(r"<b>\s*Regime:\s*(.*?)</b>(.*?)<b>\s*Net signal score:\s*(.*?)</b>", s, re.S)
    if m:
        out["regime"] = {"label": text(m.group(1)), "text": text(m.group(2))}
        sc = nums(m.group(3))
        if sc:
            out["regime"]["score"] = sc[0]
            if len(sc) > 1:
                out["regime"]["prior"] = sc[1]
    sections = re.split(r"<h3[^>]*>", s)
    heads = {}
    for sec in sections[1:]:
        h, _, body = sec.partition("</h3>")
        heads[text(h).lower()] = body
    # Top 3
    for k, body in heads.items():
        if k.startswith("top 3"):
            out["top3"] = []
            for li in re.findall(r"<li>(.*?)</li>", body, re.S):
                b = re.search(r"<b>(.*?)</b>(.*)", li, re.S)
                out["top3"].append({"head": text(b.group(1)) if b else text(li)[:90],
                                    "text": text(b.group(2)) if b else ""})
    # first table after the top 3 = snapshot
    tables = re.findall(r"<table[^>]*>(.*?)</table>", s, re.S)
    if tables:
        snap, levels = [], {}
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tables[0], re.S):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
            if len(tds) >= 4:
                row = {"asset": text(tds[0]), "close": text(tds[1]), "support": text(tds[2]),
                       "resistance": text(tds[3])}
                snap.append(row)
                k = asset_key(row["asset"])
                if k:
                    strip = lambda v: re.sub(r"\([^)]*\)", " ", v)
                    levels[k] = {"support": [x for x in nums(strip(row["support"])) if x > 0],
                                 "resistance": [x for x in nums(strip(row["resistance"])) if x > 0]}
        out["snapshot"] = snap
        out["levels"] = levels
    m = re.search(r"expected move today:</b>(.*?)</div>", s, re.S | re.I)
    if m:
        out["expected_move"] = text(m.group(1))
    if len(tables) > 1:
        sc = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tables[1], re.S):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
            if len(tds) >= 3:
                name = text(tds[0])
                sc.append({"indicator": re.sub(r"\s*\(not in net score\)", "", name), "reading": text(tds[1]),
                           "signal": text(tds[2]), "watch": "not in net score" in name})
        out["scorecard"] = sc
    for k, body in heads.items():
        if k.startswith("changes since"):
            out["changes"] = [text(li) for li in re.findall(r"<li>(.*?)</li>", body, re.S)]
            m = re.search(r"<b>\s*Prior read:(.*?)</b>(.*?)</div>", body, re.S)
            if m:
                out["prior_read"] = {"grade": text(m.group(1)), "text": text(m.group(2)).lstrip("–- ")}
        if k.startswith("analyst read"):
            t = text(body)
            sc = []
            for m in re.finditer(r"(Base|Bull|Bear)\s*(\d+)%\s*[–\-]\s*(.*?)(?=(?:Base|Bull|Bear)\s*\d+%|Base rates:|$)", t):
                sc.append({"name": m.group(1), "prob": int(m.group(2)), "text": m.group(3).strip(" .;")})
            if sc:
                out["scenarios"] = sc
        if k.startswith("triggers"):
            t = text(body)
            trig = []
            mb = re.search(r"Bullish:(.*?)(?=Bearish:|Calendar:|$)", t)
            mr = re.search(r"Bearish:(.*?)(?=Calendar:|$)", t)
            mc = re.search(r"Calendar:(.*)$", t)
            if mb:
                out.setdefault("trigger_text", {})["bullish"] = mb.group(1).strip()
                trig += parse_triggers("bull", mb.group(1))
            if mr:
                out.setdefault("trigger_text", {})["bearish"] = mr.group(1).strip()
                trig += parse_triggers("bear", mr.group(1))
            out["triggers"] = trig
            if mc:
                out["calendar"] = [x.strip() for x in mc.group(1).split("|") if x.strip()]
    return out


def build(out_dir: Path):
    bdir = ROOT / "briefs"
    days = sorted({p.stem for p in bdir.glob("20??-??-??.*")}, reverse=True)
    (out_dir / "briefs").mkdir(parents=True, exist_ok=True)
    index = []
    for day in days:
        js, hp = bdir / f"{day}.json", bdir / f"{day}.html"
        data = {}
        if hp.exists():
            try:
                data = parse_html(hp.read_text(encoding="utf-8"), day)
            except Exception as e:  # parser is a fallback only
                data = {"date": day, "parse_error": str(e)[:120]}
            (out_dir / "briefs" / f"{day}.html").write_text(hp.read_text(encoding="utf-8"), encoding="utf-8")
            data["html"] = f"briefs/{day}.html"
        if js.exists():
            try:
                j = json.loads(js.read_text(encoding="utf-8"))
                data.update({k: v for k, v in j.items() if v not in (None, "", [], {})})
                data.pop("parsed_from_html", None)
            except ValueError:
                data["json_error"] = True
        data["date"] = day
        (out_dir / "briefs" / f"{day}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        reg = data.get("regime") or {}
        index.append({"date": day, "label": reg.get("label"), "score": reg.get("score"), "prior": reg.get("prior"),
                      "top": [t.get("head") for t in (data.get("top3") or [])][:3],
                      "grade": (data.get("prior_read") or {}).get("grade")})
    (out_dir / "briefs" / "index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return index
