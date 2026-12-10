"""
Which services does each clinic CLAIM on its own website? With proof.

    python scripts/service_evidence.py          # all crawled clinics (free: uses saved pages)

Reads the pages already saved by the crawler (cache/pages/, no new website visits) and,
for each service below, keeps the first page + sentence where the clinic names it.
Saved as "services_claimed" in data/crawl/<place_id>.json:
    {"botox": {"url": "...", "quote": "...Botox and Dysport injections..."}, ...}

Owner's rule: an email may only mention a service if it is in services_claimed.
Not counted as claims: customer reviews, blog posts, questions ("Are masks the new Botox?"),
staff "favourite treatment" lines.
"""

import hashlib
import json
import re
import sys
from pathlib import Path

from bs4 import BeautifulSoup

PROJECT_DIR = Path(__file__).resolve().parent.parent
CRAWL_DIR = PROJECT_DIR / "data" / "crawl"
PAGE_CACHE = PROJECT_DIR / "cache" / "pages"

# service → words that count as the clinic naming it
SERVICES = {
    "botox": r"botox|dysport|xeomin|jeuveau|daxxify|letybo|neurotoxins?|neuromodulators?|wrinkle relaxers?",
    "lip_filler": r"lip fillers?|lip injections?|lip augmentation|lip enhancement",
    "dermal_filler": r"dermal fillers?|juv[eé]derm|restylane|\brha\b|fillers?",
    "med_spa": r"med ?spa|medical spa|medspa",
    "prp": r"\bprp\b|platelet[- ]rich plasma",
    "sculptra": r"sculptra",
    "semaglutide": r"semaglutide|tirzepatide|glp-1|medical weight loss",
    "microneedling": r"micro-?needling|skinpen|morpheus8",
    "laser_hair_removal": r"laser hair removal",
    "laser": r"\blasers?\b|\bipl\b|co2|bbl\b|moxi|halo",
    "facials": r"\bfacials?\b|hydrafacial|dermaplaning",
    "chemical_peel": r"chemical peels?|\bpeels?\b",
    "body_contouring": r"coolsculpting|body contouring|emsculpt",
    "iv_therapy": r"\biv therapy\b|\biv drips?\b|vitamin iv",
    "acne": r"\bacne\b",
}
REVIEW_HINT = re.compile(r"★|\b(reviews?|testimonials?|google review|verified by trustindex|"
                         r"stars?|recommend (her|him|them)|best (injector|esthetician) i)\b", re.I)


NOT_A_CLAIM = re.compile(r"favou?rite (treatment|service)|new botox|vs\.? botox|instead of botox|"
                         r"alternative to botox|like botox", re.I)


def page_text(url):
    f = PAGE_CACHE / (hashlib.sha256(url.encode()).hexdigest()[:24] + ".json")
    if not f.exists():
        return ""
    html = json.loads(f.read_text()).get("html") or ""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" "))


def evidence_for(crawl):
    found = {}
    for pg in crawl.get("pages", []):
        text = page_text(pg["url"])
        if not text:
            continue
        sentences = re.split(r"(?<=[.!?])\s+|\s+/\s+|\s{2,}", text)
        if re.search(r"/(blog|news|articles?|posts?)/", pg["url"], re.I):
            continue                     # blog posts discuss topics, they don't list services
        for svc, pat in SERVICES.items():
            if svc in found:
                continue
            for s in sentences:
                if s.strip().endswith("?") or NOT_A_CLAIM.search(s):
                    continue             # questions / staff favourites aren't service claims
                if re.search(pat, s, re.I) and not REVIEW_HINT.search(s) and len(s) < 400:
                    found[svc] = {"url": pg["url"], "quote": s.strip()[:220]}
                    break
    # "lip filler" also counts as dermal filler, and a med spa name on the site is a claim
    if "lip_filler" in found and "dermal_filler" not in found:
        found["dermal_filler"] = found["lip_filler"]
    return found


def main():
    files = sorted(CRAWL_DIR.glob("*.json"))
    n = 0
    for f in files:
        crawl = json.loads(f.read_text())
        if crawl.get("status") != "ok":
            continue
        crawl["services_claimed"] = evidence_for(crawl)
        f.write_text(json.dumps(crawl, indent=1))
        n += 1
    print(f"Service evidence saved for {n} clinics (data/crawl/*.json → services_claimed).")


if __name__ == "__main__":
    sys.exit(main())
