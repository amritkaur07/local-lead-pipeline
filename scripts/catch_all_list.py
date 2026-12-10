"""
Stage 4 — the catch-all send list (owner decision 2026-11-18).

    python scripts/catch_all_list.py

A "catch-all" domain accepts mail for ANY address, so no verifier can confirm a guess
there. These leads go in their own list, never "verified":
  * send_list = catch_all, ready_to_send stays NO (only verified emails are YES)
  * email = the single best guess (learned format from the website if known, else first@)
  * personal decision-maker with a full name only; no generic addresses

What this script does (free, no network):
  1. fills the best guess for catch-all rows that have no email yet,
  2. sets send_list on every row (verified / catch_all / blank),
  3. fills email_verified_by for rows checked before that column existed (all Reoon),
  4. writes data/catch_all_leads.csv (independent clinics first) for the sender.
Sending rules for the sender: docs/catch-all-sending.md.
"""

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import find_emails as fe  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent
OUT = PROJECT_DIR / "data" / "catch_all_leads.csv"
COLUMNS = ["send_order", "business_name", "contact_first_name", "contact_last_name",
           "contact_title", "email", "email_source", "domain", "city", "state",
           "ownership_type", "email_checked_on", "place_id"]


def best_guess(row, hints):
    email, source, _ = fe.site_candidate(row, hints.get(row["domain"], []))
    if email and source not in ("skip",):
        return email, source
    f, _, _ = fe.full_name(row)
    return (f"{f}@{fe.email_domain(row)}", "pattern_guess") if f else (None, None)


def main():
    rows = fe.read_rows()
    hints = fe.load_hint_patterns(rows)
    filled = backfilled = 0
    reoon_ids = set()
    if fe.CHECK_LOG.exists():           # clinics that really had a Reoon check
        reoon_ids = {x["place_id"] for x in csv.DictReader(open(fe.CHECK_LOG))
                     if ":" not in x["reoon_status"] and x["cached"] in ("no", "yes")}
    for r in rows:
        if not r.get("email_verified_by") and r["place_id"] in reoon_ids and \
                r.get("email_checked_on", "") and r["email_checked_on"] <= "2026-11-18":
            r["email_verified_by"] = "reoon"          # the only verifier used before today
            backfilled += 1
        full = r.get("contact_first_name") and r.get("contact_last_name")
        if r.get("email_status") == "catch_all" and full and not r.get("email") and r.get("domain"):
            email, source = best_guess(r, hints)
            if email and fe.personal(email, r):
                r["email"], r["email_source"] = email, source
                filled += 1
        if r.get("ready_to_send") == "YES" and r.get("email_status") == "valid":
            r["send_list"] = "verified"
        elif r.get("email_status") == "catch_all" and full and r.get("email") \
                and fe.personal(r["email"], r):
            r["send_list"] = "catch_all"
            r["ready_to_send"] = "NO"
        else:
            r["send_list"] = ""
    fe.write_rows(rows)

    group = {"": 0, "multi_location": 1, "chain": 2}
    leads = sorted((r for r in rows if r.get("send_list") == "catch_all"),
                   key=lambda r: (group.get(r.get("ownership_type", ""), 1),) + fe.priority(r))
    with open(OUT, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for i, r in enumerate(leads, 1):
            w.writerow({**r, "send_order": i})
    n_ver = sum(r.get("send_list") == "verified" for r in rows)
    print(f"\nVerified list: {n_ver}   Catch-all list: {len(leads)}   "
          f"(best guesses filled now: {filled}; old rows marked as checked by Reoon: {backfilled})")
    print(f"Saved {OUT.relative_to(PROJECT_DIR) if OUT.is_relative_to(PROJECT_DIR) else OUT} — sending rules: docs/catch-all-sending.md\n")


if __name__ == "__main__":
    main()
