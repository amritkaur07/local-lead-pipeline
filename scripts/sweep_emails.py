"""
Phase 4a — Free email sweep: look harder on each clinic's OWN website for real email
addresses before any Reoon credit is spent.

    python scripts/sweep_emails.py              # clinics with a contact, not yet email-checked
    python scripts/sweep_emails.py --all        # every clinic with a contact
    python scripts/sweep_emails.py --names "Muse"

Reads the site's sitemap (if robots.txt allows) and common pages: privacy policy, terms,
careers/jobs, blog index, booking, contact, accessibility, FAQ, press. Up to 10 extra pages
per site, same polite rules as the crawler (robots.txt, 2s between pages, honest
User-Agent, page cache). Instagram, Facebook and Google are NOT visited: they forbid
automated access.

Every personal-looking email on the clinic's domain (or Gmail etc.) is added to the
clinic's data/crawl/<place_id>.json under "personal_emails". scripts/find_emails.py then
uses them to learn the domain's email format and verify just ONE guess.
"""

import argparse
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from crawl_websites import (CRAWL_DIR, EMAIL_RE, WORKERS, PoliteFetcher,  # noqa: E402
                            classify_email, decode_cfemail, host_of, read_rows)

MAX_SWEEP_PAGES = 10
PAGE_WORDS = ["privacy", "terms", "career", "job", "join", "employment", "hiring",
              "contact", "book", "appointment", "schedule", "accessib", "faq", "press",
              "media", "blog", "about", "team", "staff", "provider", "policy", "legal"]
COMMON_PATHS = ["/privacy-policy", "/privacy", "/terms", "/terms-of-service",
                "/terms-and-conditions", "/careers", "/jobs", "/join-our-team",
                "/contact", "/contact-us", "/book", "/booking", "/accessibility",
                "/faq", "/blog"]


def emails_in(html, site_domain, business_name):
    raw = html
    for m in re.finditer(r'data-cfemail="([0-9a-fA-F]+)"', html):
        raw += " " + decode_cfemail(m.group(1))
    for m in re.finditer(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]+)", html):
        raw += " " + decode_cfemail(m.group(1))
    found = set()
    for e in EMAIL_RE.findall(raw):
        if classify_email(e, site_domain, business_name) == "personal":
            found.add(re.sub(r"^(%20|[^a-z0-9])+", "", e.lower().strip(".")))
    return found


def sitemap_pages(fetcher, root):
    """Page URLs from sitemap.xml (one level of sitemap index followed)."""
    urls = []
    _, xml, _ = fetcher.get(root + "/sitemap.xml")
    if not xml:
        return urls
    locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)
    subs = [u for u in locs if u.endswith(".xml")][:5]
    urls += [u for u in locs if not u.endswith(".xml")]
    for s in subs:
        _, sub_xml, _ = fetcher.get(s)
        if sub_xml:
            urls += [u for u in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", sub_xml)
                     if not u.endswith(".xml")]
    return urls


def score(url):
    path = urlparse(url).path.lower()
    if re.search(r"/blog/.+", path):          # individual blog posts: low value
        return 0
    return sum(1 for w in PAGE_WORDS if w in path)


def sweep(row, fetcher):
    f = CRAWL_DIR / f"{row['place_id']}.json"
    crawl = json.loads(f.read_text()) if f.exists() else {"place_id": row["place_id"],
                                                          "personal_emails": []}
    site = row["website"] if "://" in row["website"] else "https://" + row["website"]
    p = urlparse(site)
    root = f"{p.scheme}://{p.netloc}"
    host = host_of(site)
    already = {pg["url"] for pg in crawl.get("pages", [])}

    candidates = [u for u in sitemap_pages(fetcher, root) if host_of(u) == host]
    candidates += [root + c for c in COMMON_PATHS]
    ranked = sorted(dict.fromkeys(candidates), key=lambda u: -score(u))
    ranked = [u for u in ranked if score(u) > 0 and u not in already][:MAX_SWEEP_PAGES]

    known = {e["email"] for e in crawl.get("personal_emails", [])}
    new = []
    for url in ranked:
        _, html, note = fetcher.get(url)
        if not html:
            continue
        for e in emails_in(html, row["domain"], row["business_name"]) - known:
            known.add(e)
            new.append({"email": e, "url": url, "found_by": "sweep"})
    crawl.setdefault("personal_emails", []).extend(new)
    crawl["email_sweep_pages"] = len(ranked)
    crawl["email_sweep_done"] = True
    f.write_text(json.dumps(crawl, indent=1))
    return new, len(ranked)


def main():
    ap = argparse.ArgumentParser(description="Free email sweep of clinic websites.")
    ap.add_argument("--all", action="store_true", help="include clinics already email-checked")
    ap.add_argument("--names", help="comma-separated parts of clinic names")
    ap.add_argument("--refresh", action="store_true", help="sweep again even if done")
    args = ap.parse_args()

    rows = read_rows()
    todo = [r for r in rows if r.get("contact_first_name") and r.get("domain")
            and (args.all or not r.get("email_checked_on"))]
    if args.names:
        parts = [x.strip().lower() for x in args.names.split(",") if x.strip()]
        todo = [r for r in todo if any(x in r["business_name"].lower() for x in parts)]
    if not args.refresh:
        def done(r):
            f = CRAWL_DIR / f"{r['place_id']}.json"
            return f.exists() and json.loads(f.read_text()).get("email_sweep_done")
        todo = [r for r in todo if not done(r)]

    print(f"\nSweeping {len(todo)} websites for real email addresses (free)...\n")
    fetcher, total_new, with_new = PoliteFetcher(), 0, 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(sweep, r, fetcher): r for r in todo}
        for fut in as_completed(futs):
            r = futs[fut]
            try:
                new, pages = fut.result()
            except Exception as e:
                print(f"  {r['business_name'][:40]:40} failed: {type(e).__name__}")
                continue
            total_new += len(new)
            with_new += bool(new)
            shown = ", ".join(e["email"].split("@")[0] + "@" for e in new) or "-"
            print(f"  {r['business_name'][:40]:40} {pages:>2} pages  new: {shown}")
    print(f"\nNew emails found: {total_new} at {with_new} clinics.\n"
          f"Next: python scripts/find_emails.py --dry-run\n")


if __name__ == "__main__":
    main()
