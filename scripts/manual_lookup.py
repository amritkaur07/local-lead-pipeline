"""
Manual lookups for tools on the manual list in config/free_tiers.csv (no free API) and for
Instagram / Facebook bios, which may not be read automatically.

    python scripts/manual_lookup.py export [--limit 50] [--with-instagram]
        → data/manual_lookup.csv: top-priority contacts still without a usable email,
          with their website and Instagram link. Look them up by hand in the tools' web
          apps (name + company only — never their LinkedIn extensions) or on Instagram.
          Type what you find in the "email_found_by_hand" column and save.

    python scripts/manual_lookup.py import
        → reads that column. Generic addresses (info@ …) are rejected. Each address is
          queued for ONE verification on the next run of scripts/find_emails.py.
"""

import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from crawl_websites import classify_email  # noqa: E402
from find_emails import priority, read_rows, write_rows  # noqa: E402
from finders import load_tiers  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent
OUT = PROJECT_DIR / "data" / "manual_lookup.csv"
COLUMNS = ["place_id", "business_name", "contact_first_name", "contact_last_name",
           "contact_title", "domain", "website", "instagram_url", "current_status",
           "where_to_look", "instagram_bio_email_any", "email_found_by_hand", "found_with"]
STILL_OPEN = {"", "not_found", "unknown"}


def export(args):
    rows = [r for r in read_rows()
            if r.get("contact_first_name") and r.get("contact_last_name") and r.get("domain")
            and r.get("ready_to_send") != "YES" and r.get("email_status", "") in STILL_OPEN]
    if args.with_instagram:
        rows = [r for r in rows if r.get("instagram_url")]
    rows.sort(key=priority)
    rows = rows[:args.limit]
    manual = [t["tool"].capitalize() for t in load_tiers()
              if t["kind"] == "finder" and t["how_to_use"] == "manual"]
    where = (" / ".join(manual) + " (web app or Chrome extension, name + domain); "
             "Instagram & Facebook bio by hand")
    with open(OUT, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            status = (r.get("email_status") if r.get("email_checked_on") else "") \
                or "not checked yet"
            w.writerow({**r, "current_status": status, "instagram_bio_email_any": "",
                        "where_to_look": where,
                        "email_found_by_hand": "", "found_with": ""})
    print(f"Wrote {len(rows)} contacts to {OUT.relative_to(PROJECT_DIR)}. "
          f"Fill in 'email_found_by_hand', save, then run: "
          f"python scripts/manual_lookup.py import")


def do_import(args):
    if not OUT.exists():
        sys.exit("data/manual_lookup.csv not found — run export first.")
    rows = read_rows()
    by_id = {r["place_id"]: r for r in rows}
    queued = rejected = 0
    for m in csv.DictReader(open(OUT, newline="")):
        email = (m.get("email_found_by_hand") or "").strip().lower()
        r = by_id.get(m["place_id"])
        if not email or not r or r.get("ready_to_send") == "YES":
            continue
        if classify_email(email, r["domain"], r["business_name"]) != "personal":
            print(f"  rejected (generic or not the clinic's): {r['business_name']}: {email}")
            rejected += 1
            continue
        r.update(email=email, email_source="manual", email_status="not_checked",
                 email_checked_on="", ready_to_send="NO")
        queued += 1
    write_rows(rows)
    print(f"Queued {queued} hand-found emails for ONE verification each "
          f"(rejected {rejected}). Next: python scripts/find_emails.py")


def main():
    ap = argparse.ArgumentParser(description="Manual lookup list: export / import.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--limit", type=int, default=50)
    e.add_argument("--with-instagram", action="store_true",
                   help="only contacts whose clinic has an Instagram link")
    sub.add_parser("import")
    args = ap.parse_args()
    {"export": export, "import": do_import}[args.cmd](args)


if __name__ == "__main__":
    main()
