"""Checks for the push alert code: key format from the browser, message encoding, and timing rules."""
import base64
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import alerts  # noqa: E402
import sources as src  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402


def b64u(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def fake_code():
    # VAPID key as the browser exports it: raw public point and JWK "d"
    vk = ec.generate_private_key(ec.SECP256R1())
    d = vk.private_numbers().private_value.to_bytes(32, "big")
    pub = vk.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    # the browser's push subscription keys
    ck = ec.generate_private_key(ec.SECP256R1())
    p256 = ck.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    cfg = {"sub": {"endpoint": "https://web.push.apple.com/QTEST", "keys": {"p256dh": b64u(p256), "auth": b64u(os.urandom(16))}},
           "vapid": {"d": b64u(d), "pub": b64u(pub)}, "device": "iPhone"}
    return "FMD1:" + b64u(json.dumps(cfg).encode())


def test_send_encoding():
    os.environ["PUSH_CONFIG"] = fake_code()
    targets = alerts.load_targets()
    assert len(targets) == 1
    import requests
    seen = {}

    class R:
        status_code = 201
        text = ""
        headers = {}

    def post(url, data=None, headers=None, timeout=None, **kw):
        seen.update(url=url, headers=headers, n=len(data))
        return R()
    orig = requests.post
    requests.post = post
    try:
        res = alerts.send(targets, [{"id": "t1", "title": "Test", "body": "Body"}], "a@b.c")
    finally:
        requests.post = orig
    assert res[0][2] == "ok", res
    assert seen["headers"]["Content-Encoding"] == "aes128gcm"
    assert seen["headers"]["Authorization"].startswith("vapid t=")
    print("send ok:", seen["url"], seen["n"], "bytes")


def at(s):
    return datetime.fromisoformat(s).replace(tzinfo=src.ET)


def test_plan():
    cal = {"holidays": ["2026-12-25"], "events": [
        {"id": "cpi", "date": "2027-01-13", "time": "08:30", "title": "CPI (Dec)", "cat": "econ", "imp": 3},
        {"id": "ppi", "date": "2027-01-14", "time": "08:30", "title": "PPI (Dec)", "cat": "econ", "imp": 2},
        {"id": "mu", "date": "2027-01-13", "time": "16:05", "title": "MU earnings", "symbol": "MU", "cat": "earnings",
         "imp": 3, "when": "amc"},
        {"id": "x", "date": "2026-12-25", "time": None, "title": "Market closed: Christmas Day", "cat": "holiday", "imp": 2}]}
    settings = {"key_earnings": ["MU"]}
    prefs = json.loads((ROOT / "config" / "alerts.json").read_text())
    ids = lambda now, **k: [m["id"] for m in alerts.plan(at(now), cal, k.get("market", {}), None, None, k.get("brief"), prefs, settings, {})]
    assert "eve-2027-01-13" in ids("2027-01-12T20:10"), ids("2027-01-12T20:10")
    assert ids("2027-01-12T23:10") == []                      # quiet hours
    am = alerts.plan(at("2027-01-13T07:40"), cal, {}, None, None, {"date": "2027-01-13", "regime": {"label": "Calm", "score": 3}}, prefs, settings, {})
    assert am and am[0]["id"] == "am-2027-01-13" and "Brief: Calm (score +3)" in am[0]["body"], am
    assert "soon-cpi" in ids("2027-01-13T08:05")
    assert "soon-cpi" not in ids("2027-01-13T07:20")
    assert "soon-mu" in ids("2027-01-13T15:40")
    assert "eve-2026-12-25" in ids("2026-12-24T20:05")       # holiday notice
    mk = {"items": {"SPX": {"q": {"price": 6850.0}, "pct": -0.021}, "VIX": {"q": {"price": 31.0, "prev": 28.0}}}, "vol": {}}
    br = {"date": "2027-01-13", "triggers": [{"side": "bear", "asset": "SPX", "op": "<", "level": 6882.0}]}
    got = ids("2027-01-13T11:00", market=mk, brief=br)
    assert "trig-2027-01-13-bear-SPX-6882.0" in got and "vix-up-30-2027-01-13" in got and "spx-down-2027-01-13" in got, got
    # release results
    old = {"series": [{"id": "CPIAUCNS", "date": "2026-11-01", "value": 2.9, "prior": 3.0},
                      {"id": "CPILFENS", "date": "2026-11-01", "value": 3.1, "prior": 3.1}]}
    new = {"series": [{"id": "CPIAUCNS", "date": "2026-12-01", "value": 2.8, "prior": 2.9},
                      {"id": "CPILFENS", "date": "2026-12-01", "value": 3.0, "prior": 3.1}]}
    r = alerts.plan(at("2027-01-13T08:50"), cal, {}, new, old, None, prefs, settings, {})
    res = [m for m in r if m["id"].startswith("res-cpi")]
    assert res and "CPI 2.8% y/y" in res[0]["body"], r
    print("plan ok")


if __name__ == "__main__":
    test_send_encoding()
    test_plan()
