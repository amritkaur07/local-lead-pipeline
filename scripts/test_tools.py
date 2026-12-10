"""
Test each finder / verifier key on its FREE plan — costs no credits.

    python scripts/test_tools.py

For every tool with a key in .env it calls only free endpoints:
  * the account / credits endpoint, and
  * for Prospeo and Lusha, one lookup of a made-up person at example.com, which can't
    match (both vendors don't charge when nothing is found). This shows whether the
    free plan allows the API at all.
A tool whose free-plan API is refused is switched to "manual" in config/free_tiers.csv
(use its web app / Chrome extension by hand via scripts/manual_lookup.py) and drops out
of the automatic waterfall. Keys are never printed.
"""

import csv
import sys
from datetime import date
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import find_emails  # noqa: E402,F401  (loads .env)
from finders import TIERS_FILE, TOOLS, ToolUnavailable, ZeroBounce, load_tiers  # noqa: E402

PROBE = ("Zzqx", "Testperson", "example.com")


def probe(tool):
    """Returns (ok: bool, message)."""
    try:
        left = tool.remaining()
    except ToolUnavailable as e:
        return False, str(e)
    except (requests.RequestException, ValueError) as e:
        return None, f"couldn't reach it ({type(e).__name__}) — try again later"
    if tool.name in ("prospeo", "lusha"):
        try:
            res = tool.find(*PROBE)
        except ToolUnavailable as e:
            return False, f"free-plan API refused: {e}"
        except (requests.RequestException, ValueError) as e:
            return None, f"lookup test failed ({type(e).__name__}) — try again later"
        if res.get("email"):
            return True, f"API works (test lookup unexpectedly matched); credits left: {left}"
    return True, f"API works; credits left: {left}"


def set_manual(tool_name, why):
    rows = load_tiers()
    for r in rows:
        if r["tool"] == tool_name:
            r["how_to_use"] = "manual"
            r["notes"] = (f"Free-plan API refused on {date.today().isoformat()} ({why}). "
                          f"Use the web app / Chrome extension by hand.")
    with open(TIERS_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def main():
    import os
    tiers = {t["tool"]: t for t in load_tiers()}
    print()
    for name, cls in TOOLS.items():
        keys = [k for k in tiers.get(name, {}).get("env_keys", "").split(";") if k]
        if not keys or not all(os.getenv(k, "").strip() for k in keys):
            print(f"  {name:<10} no key in .env — skipped")
            continue
        if tiers[name]["how_to_use"] != "api":
            print(f"  {name:<10} already on the manual list")
            continue
        ok, msg = probe(cls())
        if ok is False:
            set_manual(name, msg)
            print(f"  {name:<10} ✗ {msg} → moved to the MANUAL list")
        else:
            print(f"  {name:<10} {'✓' if ok else '?'} {msg}")
    zb = ZeroBounce()
    if zb.enabled():
        try:
            n = zb.remaining()
            print(f"  {'zerobounce':<10} {'✓ credits left: ' + str(n) if n is not None else '? no credit count returned'}")
        except Exception as e:
            print(f"  {'zerobounce':<10} ? couldn't check ({type(e).__name__})")
    else:
        print(f"  {'zerobounce':<10} no key in .env — skipped")
    print("\nNo credits were used. Order and api/manual status: config/free_tiers.csv\n")


if __name__ == "__main__":
    main()
