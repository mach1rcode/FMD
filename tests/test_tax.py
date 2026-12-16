"""Checks for the tax guide data files (tax/*.json).

Run: python tests/test_tax.py
It checks the structure of each year file, the bracket math against the
IRS base-tax column, the order of thresholds, and the change from the
prior year (to catch typing errors).
"""
import json, os, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tax")
STATUSES = ["single", "mfj", "mfs", "hoh", "trust"]
# Values that may go down or jump more than MAX_JUMP from one year to the next.
JUMP_OK = {"other.salt_cap", "other.salt_magi", "other.salt_cap_mfs", "other.salt_magi_mfs",
           "other.ctc", "other.ctc_refundable", "social_security.cola", "gift_estate.annual",
           "amt.phaseout_rate", "medicare.magi_year",
           "medicare.irmaa.mfs"}  # MFS top tier = $500,000 less the first tier, so it can fall
MAX_JUMP = 0.12
errors = []


def err(msg):
    errors.append(msg)


def load(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return json.load(f)


def flat(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flat(v, key + "."))
        else:
            out[key] = v
    return out


def check_brackets(y, b):
    for st in STATUSES:
        rows = b.get(st)
        if not rows:
            err(f"{y}: brackets.{st} missing")
            continue
        if rows[0][0] != 0 or rows[0][2] != 0:
            err(f"{y}: brackets.{st} must start at 0 with base 0")
        tax = 0.0
        for i in range(1, len(rows)):
            lo, rate, base = rows[i - 1]
            hi = rows[i][0]
            if hi <= lo:
                err(f"{y}: brackets.{st} row {i} threshold not ascending")
            if rows[i][1] <= rate:
                err(f"{y}: brackets.{st} row {i} rate not ascending")
            tax += (hi - lo) * rate
            if abs(tax - rows[i][2]) > 0.01:
                err(f"{y}: brackets.{st} row {i} base {rows[i][2]} != computed {tax:.2f}")
        if rows[-1][1] != 0.37:
            err(f"{y}: brackets.{st} top rate is {rows[-1][1]}, expected 0.37")


def check_year(y, d):
    for k in ["brackets", "cap_gains", "std_deduction", "gift_estate", "amt", "other", "social_security",
              "medicare", "ira", "hsa", "plans", "fixed", "sources"]:
        if k not in d:
            err(f"{y}: section {k} missing")
    if d.get("year") != y:
        err(f"{y}: year field is {d.get('year')}")
    if d.get("status") not in ("final", "partial"):
        err(f"{y}: status must be final or partial")
    if d.get("status") == "final" and d.get("pending"):
        err(f"{y}: status final but pending is not empty")
    check_brackets(y, d.get("brackets", {}))
    for st in STATUSES:
        z, f = d["cap_gains"].get(st, [0, 0])
        if not (0 < z < f):
            err(f"{y}: cap_gains.{st} must be 0 < zero-rate top < 15%-rate top")
    ir = d["medicare"]["irmaa"]
    if len(ir["single"]) != 5 or len(ir["mfj"]) != 5 or len(ir["mfs"]) != 2 or len(ir["b"]) != 6 or len(ir["d"]) != 6:
        err(f"{y}: medicare.irmaa has the wrong number of tiers")
    for k in ("single", "mfj", "mfs", "b", "d"):
        if ir[k] != sorted(ir[k]):
            err(f"{y}: medicare.irmaa.{k} not ascending")
    if abs(ir["b"][0] - d["medicare"]["part_b"]) > 0.001:
        err(f"{y}: irmaa first tier must equal the standard Part B premium")
    ult = d["fixed"]["ult"]
    ages = sorted(int(a) for a in ult)
    if ages != list(range(72, 121)):
        err(f"{y}: fixed.ult must cover ages 72 to 120")
    vals = [ult[str(a)] for a in ages]
    if any(b >= a for a, b in zip(vals, vals[1:])):
        err(f"{y}: fixed.ult divisors must go down with age")
    for s in d["sources"]:
        if not s.get("url", "").startswith("https://") or not s.get("label"):
            err(f"{y}: bad source entry {s}")
    for k, v in flat(d).items():
        if v is None and not k.startswith("pending"):
            if d.get("status") == "final":
                err(f"{y}: {k} is null but status is final")


def check_change(y0, d0, y1, d1):
    a, b = flat(d0), flat(d1)
    for k, v1 in b.items():
        if k.startswith(("fixed.", "sources", "brackets", "year", "updated", "status", "pending")):
            continue
        v0 = a.get(k)
        if isinstance(v0, list) and isinstance(v1, list):
            pairs = [(x, z) for x, z in zip(v0, v1) if isinstance(x, (int, float)) and isinstance(z, (int, float))]
        elif isinstance(v0, (int, float)) and isinstance(v1, (int, float)):
            pairs = [(v0, v1)]
        else:
            continue
        for x, z in pairs:
            if k in JUMP_OK or x == 0:
                continue
            ch = (z - x) / abs(x)
            if ch < 0:
                err(f"{y1}: {k} fell from {x} ({y0}) to {z}")
            elif ch > MAX_JUMP:
                err(f"{y1}: {k} rose {ch:.0%} from {x} ({y0}) to {z} — check the source")


def main():
    idx = load("index.json")
    listed = {e["year"]: e for e in idx["years"]}
    files = sorted(int(f[:-5]) for f in os.listdir(ROOT) if f[:-5].isdigit() and f.endswith(".json"))
    if sorted(listed) != files:
        err(f"index.json years {sorted(listed)} do not match files {files}")
    data = {y: load(f"{y}.json") for y in files}
    full = [y for y in files if not listed.get(y, {}).get("compare_only")]
    for y in full:
        check_year(y, data[y])
        if listed[y].get("status") != data[y].get("status"):
            err(f"{y}: status in index.json does not match the file")
    for y0, y1 in zip(full, full[1:]):
        check_change(y0, data[y0], y1, data[y1])
    if errors:
        print("Tax data check FAILED:")
        for e in errors:
            print(" -", e)
        sys.exit(1)
    print(f"Tax data check OK: years {files} (full: {full})")


if __name__ == "__main__":
    main()
