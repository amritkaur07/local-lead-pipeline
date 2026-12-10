"""
Owner names hidden in the clinic's own business name (free, no lookups).

    python scripts/names_from_business.py --dry-run   # show what it would fill
    python scripts/names_from_business.py

Many clinics are named after the doctor or owner:
  "Dr. Jhonny A Salomon Plastic Surgery"        → Jhonny Salomon
  "Steven E. Rasmussen, MD, FAAD / ARC Derm…"   → Steven Rasmussen
  "Skincare By Amy Peterson"                    → Amy Peterson
  "Austin Cosmetic Surgery: Dr. Michelle Cabret & Dr. Kimberly Prock" → Michelle Cabret

High precision on purpose — only these shapes are accepted:
  1. "Dr." / "Dr" + First [Middle] Last
  2. First [Middle] Last + ", MD / DO / RN / NP / PA-C / APRN / FNP…"
  3. "by" + First [Middle] Last (two or more capitalised name words)
Name words that are business words (Med, Spa, Laser, Skin, Austin…) are rejected.
Only BLANK name cells are filled (never overwrites). Title says where it came from:
"Named in the clinic's business name"; role "other" (the name alone doesn't prove
they own it). Chains are skipped.
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from find_emails import read_rows, write_rows  # noqa: E402

NOT_NAMES = {w.lower() for w in """
Med Medical Medspa Spa Aesthetic Aesthetics Beauty Laser Skin Skincare Clinic Center Centre
Institute Wellness Studio Dental Dentistry Dermatology Derm Surgery Plastic Cosmetic Face
Body Lounge Bar Group Associates Health Care Rejuvenation Anti Aging The And Of At By For
Lip Lips Botox Injector Injections Injectables Nurse Doctor Dr MD DO RN NP Smile Smiles
Family Advanced Premier Elite Luxury Modern Glow Radiance Pure Natural New Young Youth
Austin Miami Scottsdale Dallas Houston Phoenix Texas Florida Arizona California Beach
Downtown North South East West Park Lake Hills Valley City Vein Hair Removal Wellness
Collective Co Company LLC Inc PLLC PC PA Medicine Practice Partners Specialists Services
Upper Lower Side Sculpt Omni Periodontics Implants Solutions Marie Ann Anne Lynn Rose Mae
""".split()}
CREDS = r"(?:MD|M\.D\.|DO|D\.O\.|RN|NP|PA-C|PA|APRN|ARNP|FNP|FNP-C|DNP|DDS|DMD|FACS|FAAD|MSN|BSN)"
NAME = r"([A-Z][a-zà-ÿ'’-]{1,20}(?:[A-Z][a-zà-ÿ'’-]{1,15})?)"   # also McKee, DiGiorgio
MID = r"(?:\s+[A-Z]\.?|\s+([A-Z][a-zà-ÿ'’-]{1,20}))?"

PATTERNS = [
    ("dr", re.compile(rf"\bDr\.?\s+{NAME}{MID}\s+{NAME}")),
    ("credentials", re.compile(rf"{NAME}{MID}\s+{NAME},?\s+{CREDS}\b")),
    ("by", re.compile(rf"\b[Bb]y\s+(?:Dr\.?\s+)?{NAME}{MID}\s+{NAME}\b")),
]


def name_in(business):
    for how, pat in PATTERNS:
        m = pat.search(business)
        if not m:
            continue
        first, mid, last = m.group(1), m.group(2), m.group(3)
        bad = lambda w: w.lower() in NOT_NAMES or w.lower().rstrip("'s") in NOT_NAMES
        if bad(last) and mid and not bad(mid):
            last = mid          # "Jean Rhee Upper East Side" → Jean Rhee
        if bad(first) or bad(last):
            continue
        return first, last, how
    return None


def main():
    ap = argparse.ArgumentParser(description="Owner names from the business name.")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    rows = read_rows()
    filled = []
    for r in rows:
        if r.get("contact_first_name") or r.get("ownership_type") == "chain":
            continue
        hit = name_in(r.get("business_name", ""))
        if not hit:
            continue
        first, last, how = hit
        filled.append((r, first, last, how))
        if not args.dry_run:
            r.update(contact_first_name=first, contact_last_name=last,
                     contact_title="Named in the clinic's business name", contact_role="other",
                     contact_credentials="Dr." if how == "dr" else "",
                     contact_source_url="business name on Google")
    for r, f, l, how in filled[:40]:
        print(f"  {r['business_name'][:60]:60} → {f} {l}   ({how})")
    if len(filled) > 40:
        print(f"  … and {len(filled) - 40} more")
    if not args.dry_run:
        write_rows(rows)
    print(f"\n{'Would fill' if args.dry_run else 'Filled'} {len(filled)} names from business names "
          f"(blank cells only).")


if __name__ == "__main__":
    main()
