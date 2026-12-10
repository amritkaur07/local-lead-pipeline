"""
Free owner-name finder: the US government's NPI Registry (official public API, no key).

    python scripts/npi_names.py --dry-run     # which clinics would be looked up
    python scripts/npi_names.py               # look them up (free), fill blank names

Why: many med spas are registered healthcare organisations. Their NPI record names an
"authorized official" (often the owner) and lists the clinic's location address and
"doing business as" names.

How a match is accepted (strict, to avoid naming the wrong person):
  * same ZIP code, same street number and street name as the Google listing, AND
  * a distinctive word of the clinic name appears in the NPI organisation / DBA name,
    OR it is the only organisation registered at that street address.
Only blank cells are filled (a first-name-only contact gets a last name only when the
first names agree). Phone and fax numbers in the reply are thrown away before saving.

Polite: one request per ZIP code (cached in cache/npi/), 1 second apart.
The script's network access needs npiregistry.cms.hhs.gov to be allowed.
"""

import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path

import requests

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_FILE = PROJECT_DIR / "data" / "discovered.csv"
CACHE = PROJECT_DIR / "cache" / "npi"
URL = "https://npiregistry.cms.hhs.gov/api/"
HEADERS = {"User-Agent": "MedSpaLeadListBot/1.0 (research script; NPI public API)"}
GAP = 1.0

GENERIC_WORDS = {"the", "and", "of", "at", "by", "a", "llc", "pllc", "pc", "pa", "inc", "co",
                 "corp", "ltd", "med", "medical", "medspa", "spa", "aesthetic", "aesthetics",
                 "clinic", "center", "centre", "wellness", "skin", "beauty", "laser", "health",
                 "institute", "studio", "lounge", "bar", "cosmetic", "cosmetics", "group",
                 "associates", "md", "dr", "rn", "np", "rejuvenation", "anti", "aging",
                 "facial", "body", "face", "injectables", "plastic", "surgery", "dermatology",
                 "tx", "fl", "az", "ca", "ny"}
DIRECTIONS = {"N", "S", "E", "W", "NE", "NW", "SE", "SW", "NORTH", "SOUTH", "EAST", "WEST"}


def words(name):
    return {w for w in re.findall(r"[a-z0-9]+", (name or "").lower())
            if w not in GENERIC_WORDS and len(w) > 2}


def street_key(addr):
    """'1611 W 6th St, Austin…' → ('1611', '6TH'); None if no street number."""
    first = (addr or "").split(",")[0].upper()
    toks = re.findall(r"[A-Z0-9]+", first)
    if not toks or not toks[0].isdigit():
        return None
    rest = [t for t in toks[1:] if t not in DIRECTIONS]
    return (toks[0], rest[0] if rest else "")


def zip_of(addr):
    m = re.search(r"\b[A-Z]{2} (\d{5})\b", addr or "")
    return m.group(1) if m else None


def role_from(title):
    t = (title or "").lower()
    if re.search(r"owner|founder|member|principal|partner|proprietor", t):
        return "owner_founder"
    if re.search(r"\bceo\b|chief executive|president", t):
        return "ceo"
    if "medical director" in t:
        return "medical_director"
    if re.search(r"manager|administrator|director|office", t):
        return "manager"
    return "other"


def nice(name):
    return " ".join(p.capitalize() if p.isupper() or p.islower() else p
                    for p in (name or "").strip().split())


def slim(result):
    """Keep only what we need — never phone/fax numbers."""
    b = result.get("basic", {})
    loc = next((a for a in result.get("addresses", [])
                if a.get("address_purpose") == "LOCATION"), {})
    return {"npi": str(result.get("number", "")),
            "org": b.get("organization_name", ""),
            "dba": [o.get("organization_name", "") for o in result.get("other_names", [])
                    if o.get("organization_name")],
            "first": b.get("authorized_official_first_name", ""),
            "last": b.get("authorized_official_last_name", ""),
            "title": b.get("authorized_official_title_or_position", ""),
            "credential": b.get("authorized_official_credential", ""),
            "address_1": loc.get("address_1", ""), "address_2": loc.get("address_2", ""),
            "zip": (loc.get("postal_code") or "")[:5],
            "taxonomy": next((t.get("desc", "") for t in result.get("taxonomies", [])
                              if t.get("primary")), "")}


def lookup_zip(zip5, session, last_call):
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{zip5}.json"
    if path.exists():
        return json.loads(path.read_text()), True
    out, skip = [], 0
    while True:
        wait = GAP - (time.time() - last_call[0])
        if wait > 0:
            time.sleep(wait)
        r = session.get(URL, timeout=30, headers=HEADERS, params={
            "version": "2.1", "postal_code": zip5, "enumeration_type": "NPI-2",
            "address_purpose": "LOCATION", "limit": 200, "skip": skip})
        last_call[0] = time.time()
        if r.status_code != 200:
            raise RuntimeError(f"NPI Registry error {r.status_code}")
        data = r.json()
        if "Errors" in data:
            raise RuntimeError(f"NPI Registry said: {data['Errors']}")
        if "results" not in data:
            raise RuntimeError("NPI Registry sent an unexpected reply (not cached)")
        out += [slim(x) for x in data["results"]]
        if len(data["results"]) < 200 or skip >= 1000:
            break
        skip += 200
    path.write_text(json.dumps(out))
    return out, False


def best_match(row, records):
    key = street_key(row["address"])
    if not key:
        return None, "no street number"
    here = [x for x in records if street_key(x["address_1"]) == key and x["first"] and x["last"]]
    if not here:
        return None, "no organisation at this address"
    mine = words(row["business_name"])
    named = [x for x in here if mine & (words(x["org"]) | set().union(*map(words, x["dba"] or [""])))]
    if len(named) == 1:
        return named[0], "name and address match"
    if not named and len(here) == 1:
        return here[0], "only organisation at this address"
    return None, "several organisations at this address — left alone"


def needs_name(r):
    return bool(r.get("address")) and not (r.get("contact_first_name") and r.get("contact_last_name"))


def apply_match(row, m):
    first, last = nice(m["first"]), nice(m["last"])
    if row.get("contact_first_name"):
        if row["contact_first_name"].strip().lower() != first.lower():
            return False
        row["contact_last_name"] = last
        return True
    for col, val in [("contact_first_name", first), ("contact_last_name", last),
                     ("contact_title", f"{nice(m['title'])} (NPI authorized official)"),
                     ("contact_role", role_from(m["title"])),
                     ("contact_credentials", m["credential"]),
                     ("contact_source_url",
                      f"https://npiregistry.cms.hhs.gov/provider-view/{m['npi']}")]:
        if not row.get(col) and val:
            row[col] = val
    return True


def main():
    ap = argparse.ArgumentParser(description="Fill missing owner names from the NPI Registry.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int)
    args = ap.parse_args()

    rows = list(csv.DictReader(open(DATA_FILE, newline="")))
    columns = list(rows[0].keys())
    todo = [r for r in rows if needs_name(r) and zip_of(r["address"])]
    if args.limit:
        todo = todo[:args.limit]
    zips = sorted({zip_of(r["address"]) for r in todo})
    new_zips = [z for z in zips if not (CACHE / f"{z}.json").exists()]
    print(f"\n{len(todo)} clinics without a full name, in {len(zips)} ZIP codes "
          f"({len(new_zips)} not looked up yet, ~{len(new_zips) * GAP:.0f}s). Free.")
    if args.dry_run:
        return

    session, last_call = requests.Session(), [0.0]
    filled = Counter()
    try:
        for r in todo:
            try:
                recs, _ = lookup_zip(zip_of(r["address"]), session, last_call)
            except requests.RequestException as e:
                sys.exit(f"Can't reach the NPI Registry ({type(e).__name__}). If this runs in "
                         f"Claude Code, allow npiregistry.cms.hhs.gov for scripts first.")
            m, why = best_match(r, recs)
            if m and apply_match(r, m):
                filled["filled"] += 1
                print(f"  {r['business_name'][:40]:40} {nice(m['first'])} {nice(m['last'])}"
                      f"  ({nice(m['title']) or 'no title'}; {why})")
            else:
                filled[why if not m else "first name on file differs"] += 1
    finally:
        tmp = DATA_FILE.with_suffix(".tmp")
        with open(tmp, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=columns)
            w.writeheader()
            w.writerows(rows)
        tmp.replace(DATA_FILE)
    print(f"\nResult: {dict(filled)}\nOnly blank cells were filled.\n")


from collections import Counter  # noqa: E402

if __name__ == "__main__":
    main()
