"""
Phase 3a — Visit each clinic's website (politely) and collect clues. Free: no paid APIs.

    python scripts/crawl_websites.py --limit 10            # first 10 not-yet-crawled clinics
    python scripts/crawl_websites.py --names "Muse,Look Lab"   # only clinics whose name matches
    python scripts/crawl_websites.py                       # everything not yet crawled
    python scripts/crawl_websites.py --deep                # deeper re-read, capped per run:
                                                           #   ≤300 sites or ~60 min (defaults;
                                                           #   --max-sites / --max-minutes);
                                                           #   the next run continues the rest

Per clinic it reads the homepage plus up to 6 likely pages (About, Team, Meet..., Contact,
Locations) and saves what it found to data/crawl/<place_id>.json:
  * personal emails on the clinic's own domain or Gmail/Yahoo/etc. (generic info@ style
    addresses and the business's own mailbox are dropped)
  * Instagram link
  * short text snippets around job titles (Founder, Owner, CEO, Medical Director, RN...)
    → used by scripts/pick_contacts.py to choose the main decision-maker
  * medical-treatment words (Botox, filler, injector...) → tells med spas from day spas
  * number of locations listed on the site → chain / multi-location hint

Politeness: obeys robots.txt, waits CRAWLER_SECONDS_BETWEEN_REQUESTS between requests to the
same website, identifies itself in the User-Agent, never fills in forms.
Pages are cached in cache/pages/, so re-runs don't hit the websites again.

Then it fills BLANK cells in data/discovered.csv: instagram_url, med_spa_check, crawl_status,
and ownership_type when the site lists several locations. It never overwrites your edits.
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from urllib.parse import urljoin, urldefrag, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG = PROJECT_DIR / "config"
DATA_FILE = PROJECT_DIR / "data" / "discovered.csv"
CRAWL_DIR = PROJECT_DIR / "data" / "crawl"
PAGE_CACHE = PROJECT_DIR / "cache" / "pages"
load_dotenv(PROJECT_DIR / ".env")

DELAY = float(os.getenv("CRAWLER_SECONDS_BETWEEN_REQUESTS") or 2)
CONTACT = (os.getenv("CRAWLER_CONTACT_EMAIL") or "").strip()
USER_AGENT = "MedSpaLeadListBot/1.0 (polite research crawler; obeys robots.txt" + (
    f"; contact {CONTACT})" if CONTACT else ")")
MAX_EXTRA_PAGES = 6
MAX_BYTES = 2_000_000
WORKERS = 6            # different websites crawled side by side; each site one page at a time
SNIPPET_CHAR_LIMIT = 4500

FREE_MAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "me.com",
             "aol.com", "live.com", "msn.com", "protonmail.com", "proton.me"}

LINK_WORDS = {"founder": 6, "owner": 5, "about": 5, "team": 5, "staff": 5, "meet": 5,
              "leadership": 4, "provider": 4, "who-we-are": 4, "our-story": 4, "story": 3,
              "bio": 3, "injector": 3, "contact": 3, "locations": 2, "doctor": 2, "dr-": 2,
              "nurse": 2, "who": 2}
FALLBACK_PATHS = ["/about", "/about-us", "/our-team", "/team", "/meet-the-team", "/contact",
                  "/contact-us"]
# --deep (sites where no full name was found the first time): more pages, more words.
DEEP_EXTRA_PAGES = 15
DEEP_LINK_WORDS = {"providers": 5, "our-providers": 6, "practitioner": 4, "physician": 4,
                   "medical-director": 6, "director": 3, "who-we-are": 4, "experts": 3,
                   "specialist": 2, "aesthetician": 2, "esthetician": 2, "founder": 6,
                   "dr": 2, "md": 1, "rn": 1, "np": 1, "credentials": 2, "history": 2}
DEEP_FALLBACK_PATHS = ["/providers", "/our-providers", "/meet-our-team", "/our-staff",
                       "/staff", "/about/our-team", "/about-us/our-team", "/meet-the-staff",
                       "/our-story", "/founder", "/meet-the-founder", "/who-we-are",
                       "/medical-director", "/team-members", "/leadership"]

TITLE_WORDS = re.compile(
    r"\b(co-?founder|founder|founded|owner|owned|ceo|chief executive|president|"
    r"medical director|clinical director|clinic director|director of|practice manager|"
    r"lead injector|nurse injector|aesthetic nurse|nurse practitioner|physician assistant|"
    r"esthetician|aesthetician|injector|meet dr|meet our|meet the|who is)\b", re.I)
CREDENTIALS = re.compile(r"\b(MD|M\.D\.|DO|RN|BSN|MSN|NP|NP-C|FNP|FNP-C|ARNP|APRN|PA-C|"
                         r"DNP|LE|FAAD|FACS)\b")
MEDICAL_WORDS = ["botox", "dysport", "xeomin", "jeuveau", "daxxify", "neurotoxin", "filler",
                 "juvederm", "juvéderm", "restylane", "rha", "sculptra", "radiesse", "kybella",
                 "injector", "injectable", "lip flip", "prp", "prf", "microneedling",
                 "morpheus8", "coolsculpting", "laser hair", "ipl", "co2 laser", "semaglutide",
                 "tirzepatide", "pdo thread", "chemical peel", "medical director"]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
INSTAGRAM_RE = re.compile(r"instagram\.com/([A-Za-z0-9_.]{2,30})", re.I)
NOT_HANDLES = {"p", "reel", "reels", "explore", "stories", "tv", "accounts", "share", "about"}
LOCATION_PATH_RE = re.compile(r"/(locations?|clinics?|offices?|spas?)/([a-z0-9-]+)/?$", re.I)


# ---------- small helpers ----------

def read_list(path):
    if not path.exists():
        return []
    return [l.strip().lower() for l in path.read_text().splitlines()
            if l.strip() and not l.strip().startswith("#")]


GENERIC = set(read_list(CONFIG / "generic_email_prefixes.txt"))


def host_of(url):
    h = urlparse(url).netloc.lower().split(":")[0]
    return h[4:] if h.startswith("www.") else h


def alnum(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def decode_cfemail(hexstr):
    """Websites behind Cloudflare hide emails; this reverses that (it's simple XOR)."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def classify_email(email, site_domain, business_name):
    """Returns 'personal', 'generic', or None (ignore: not the clinic's, junk, etc.)."""
    email = re.sub(r"^(%20|[^a-z0-9])+", "", email.lower().strip("."))
    local, _, dom = email.partition("@")
    if not local or dom.split(".")[-1] in ("png", "jpg", "jpeg", "gif", "webp", "svg", "css", "js"):
        return None
    if dom.startswith("www."):
        dom = dom[4:]
    own = site_domain and (dom == site_domain or dom.endswith("." + site_domain))
    if not own and dom not in FREE_MAIL:
        return None  # web agency, booking platform, example.com, etc.
    base = local.split("+")[0]
    tokens = [t for t in re.split(r"[._-]", base) if t]
    if base in GENERIC or (tokens and tokens[0] in GENERIC):
        return "generic"
    # glued-on generic words, e.g. infoaustin@, austininquiry@, officemanager@
    flat_base = alnum(base)
    for g in GENERIC:
        g = alnum(g)
        if (len(g) >= 5 or g == "info") and (flat_base.startswith(g) or flat_base.endswith(g)):
            return "generic"
    # the business's own mailbox, e.g. exampleclinic@gmail.com
    flat = alnum(base)
    if len(flat) >= 5 and (flat in alnum(site_domain) or flat in alnum(business_name)
                           or alnum(site_domain.split(".")[0]) in flat
                           or alnum(business_name)[:8] in flat
                           or "medspa" in flat or "medicalspa" in flat):
        return "generic"
    return "personal"


# ---------- polite fetching ----------

class PoliteFetcher:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT,
                                     "Accept": "text/html,application/xhtml+xml"})
        self.robots = {}
        self.blocked = set()   # sites that refuse automated visitors (e.g. Cloudflare check)
        self.last_hit = {}
        self.lock = threading.Lock()

    def _robots(self, url):
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self.robots:
            rp = RobotFileParser()
            try:
                self._wait(p.netloc)
                r = self.session.get(base + "/robots.txt", timeout=(5, 10))
                if r.status_code in (401, 403):
                    rp.parse(["User-agent: *", "Disallow: /"])
                    self.blocked.add(base)
                elif r.status_code >= 400:
                    rp.parse([])
                else:
                    rp.parse(r.text.splitlines())
            except requests.RequestException:
                rp.parse([])
            self.robots[base] = rp
        return self.robots[base]

    def _wait(self, netloc, extra=0.0):
        delay = max(DELAY, extra)
        with self.lock:
            last = self.last_hit.get(netloc, 0)
            wait = last + delay - time.time()
            self.last_hit[netloc] = max(time.time(), last + delay)
        if wait > 0:
            time.sleep(wait)

    def get(self, url):
        """Returns (final_url, html, note). html is None when not fetched."""
        cache = PAGE_CACHE / (hashlib.sha256(url.encode()).hexdigest()[:24] + ".json")
        if cache.exists():
            c = json.loads(cache.read_text())
            return c["final_url"], c["html"], c["note"]

        rp = self._robots(url)
        if not rp.can_fetch(USER_AGENT, url):
            p = urlparse(url)
            if f"{p.scheme}://{p.netloc}" in self.blocked:
                return url, None, "blocked_by_site"
            return url, None, "blocked_by_robots"
        crawl_delay = rp.crawl_delay(USER_AGENT) or 0
        self._wait(urlparse(url).netloc, float(crawl_delay))
        try:
            r = self.session.get(url, timeout=(6, 20), stream=True, allow_redirects=True)
            ctype = r.headers.get("Content-Type", "")
            if r.status_code != 200:
                result = (r.url, None, f"http_{r.status_code}")
            elif "html" not in ctype and "xml" not in ctype:   # web pages + sitemaps
                result = (r.url, None, "not_html")
            else:
                raw = r.raw.read(MAX_BYTES, decode_content=True)
                result = (r.url, raw.decode(r.encoding or "utf-8", errors="replace"), "ok")
            r.close()
        except requests.RequestException as e:
            return url, None, f"error_{type(e).__name__}"  # not cached: may be temporary
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"final_url": result[0], "html": result[1],
                                     "note": result[2]}))
        return result


# ---------- reading one page ----------

def page_text_lines(soup):
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "form"]):
        tag.decompose()
    lines = [re.sub(r"\s+", " ", l).strip() for l in soup.get_text("\n").splitlines()]
    return [l for l in lines if l]


def snippets_from(lines):
    """Text around job titles. Overlapping windows are merged so nothing repeats."""
    hits = [i for i, line in enumerate(lines)
            if len(line) <= 400 and (TITLE_WORDS.search(line) or CREDENTIALS.search(line))]
    windows = []
    for i in hits:
        lo, hi = max(0, i - 2), min(len(lines), i + 3)
        if windows and lo <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], hi)
        else:
            windows.append([lo, hi])
    return [" / ".join(lines[lo:hi])[:900] for lo, hi in windows]


def json_ld_people(soup):
    """Structured data some sites include: founder / employee names."""
    found = []
    for tag in soup.find_all("script", type="application/ld+json"):
        txt = tag.string or ""
        for key in ("founder", "employee"):  # not "author": those are review writers
            for m in re.finditer(rf'"{key}"\s*:\s*(\{{[^{{}}]*\}}|\[[^\]]*\])', txt):
                found.append(f"[structured data {key}] {m.group(1)[:300]}")
    return found


def candidate_links(soup, page_url, site_host, deep=False):
    words = {**LINK_WORDS, **DEEP_LINK_WORDS} if deep else LINK_WORDS
    scored = {}
    for a in soup.find_all("a", href=True):
        href = urldefrag(urljoin(page_url, a["href"]))[0]
        if not href.startswith("http") or host_of(href) != site_host:
            continue
        if re.search(r"\.(pdf|jpe?g|png|gif|webp|mp4|zip)$", href, re.I):
            continue
        text = (a.get_text(" ", strip=True) or "").lower()
        path = urlparse(href).path.lower()
        score = sum(w for k, w in words.items() if k in path or k in text)
        if score:
            scored[href] = max(scored.get(href, 0), score)
    return [u for u, _ in sorted(scored.items(), key=lambda kv: -kv[1])]


# ---------- one clinic ----------

def crawl_clinic(row, fetcher, deep=False):
    start = row["website"]
    result = {"place_id": row["place_id"], "business_name": row["business_name"],
              "website": start, "crawled_on": date.today().isoformat(), "pages": [],
              "personal_emails": [], "generic_email_count": 0, "instagram": "",
              "medical_words": [], "location_links": 0, "snippets": [], "status": ""}
    if deep:
        result["deep"] = True
    fetch_url = start if "://" in start else "https://" + start
    final, html, note = fetcher.get(fetch_url)
    if html is None and fetch_url.startswith("https://") and note.startswith("error"):
        final, html, note = fetcher.get("http://" + fetch_url[8:])
    result["pages"].append({"url": fetch_url, "note": note})
    if html is None:
        result["status"] = note if note.startswith("blocked") else "unreachable"
        return result

    site_host = host_of(final)
    site_domain = row.get("domain") or site_host
    emails, generic, insta, medical, snippets = {}, 0, Counter(), set(), []
    location_paths = set()
    queue, seen = [], {fetch_url, final}

    def read(url, html):
        nonlocal generic
        soup = BeautifulSoup(html, "html.parser")
        raw_html = html
        for m in re.finditer(r'data-cfemail="([0-9a-fA-F]+)"', raw_html):
            raw_html += " " + decode_cfemail(m.group(1))
        for m in re.finditer(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]+)", raw_html):
            raw_html += " " + decode_cfemail(m.group(1))
        for e in set(EMAIL_RE.findall(raw_html)):
            kind = classify_email(e, site_domain, row["business_name"])
            if kind == "personal":
                emails.setdefault(e.lower(), url)
            elif kind == "generic":
                generic += 1
        for h in INSTAGRAM_RE.findall(raw_html):
            if h.lower() not in NOT_HANDLES:
                insta[h.lower().rstrip(".")] += 1
        for a in soup.find_all("a", href=True):
            href = urljoin(url, a["href"])
            if host_of(href) == site_host:
                m = LOCATION_PATH_RE.search(urlparse(href).path)
                if m:
                    location_paths.add(m.group(2).lower())
        links = candidate_links(soup, url, site_host, deep)
        people = json_ld_people(soup)
        lines = page_text_lines(soup)
        text = " ".join(lines).lower()
        medical.update(w for w in MEDICAL_WORDS if re.search(rf"\b{re.escape(w)}\b", text))
        for s in people + snippets_from(lines):
            snippets.append({"url": url, "text": s})
        return links

    for link in read(final, html):
        if link not in seen:
            queue.append(link)
            seen.add(link)
    root = f"{urlparse(final).scheme}://{urlparse(final).netloc}"
    if len(queue) < 3:
        queue += [root + p for p in FALLBACK_PATHS if root + p not in seen]
    if deep:
        queue += [root + p for p in FALLBACK_PATHS + DEEP_FALLBACK_PATHS
                  if root + p not in seen and root + p not in queue]

    fetched_extra = 0
    limit = DEEP_EXTRA_PAGES if deep else MAX_EXTRA_PAGES
    for url in queue:
        if fetched_extra >= limit:
            break
        f2, h2, n2 = fetcher.get(url)
        result["pages"].append({"url": url, "note": n2})
        if h2 is None:
            continue
        fetched_extra += 1
        read(f2, h2)

    own_domain_emails = sum(1 for e in emails if e.split("@")[1].endswith(site_domain))

    # de-duplicate snippets and keep the size manageable for the AI step
    uniq, total = [], 0
    home = {fetch_url, final}
    snippets.sort(key=lambda s: s["url"] in home)  # About/Team pages first
    for s in snippets:
        if any(s["text"] == u["text"] for u in uniq):
            continue
        if total + len(s["text"]) > SNIPPET_CHAR_LIMIT * (2 if deep else 1):
            continue
        uniq.append(s)
        total += len(s["text"])

    result.update(personal_emails=[{"email": e, "url": u} for e, u in emails.items()],
                  generic_email_count=generic,
                  instagram=f"https://www.instagram.com/{insta.most_common(1)[0][0]}/" if insta else "",
                  medical_words=sorted(medical), location_links=len(location_paths),
                  # 8+ addresses on the clinic's own domain = almost always one per location
                  location_mailboxes=own_domain_emails if own_domain_emails >= 8 else 0,
                  snippets=uniq, status="ok")
    return result


# ---------- updating discovered.csv ----------

def med_spa_check(res):
    if res["status"] != "ok":
        return ""
    n = len(res["medical_words"])
    return "yes" if n >= 2 else ("unclear" if n == 1 else "no_medical_words_found")


def apply_results(rows, results):
    """Fill BLANK cells only (plus upgrading labels the scripts set themselves)."""
    changed = 0
    for r in rows:
        res = results.get(r["place_id"])
        # files made only by other scripts (e.g. the email sweep) have no crawl result yet
        if not res or "status" not in res:
            continue
        before = dict(r)
        r["crawl_status"] = res["status"]   # always the latest crawl result
        if not r.get("instagram_url") and res["instagram"]:
            r["instagram_url"] = res["instagram"]
        if not r.get("med_spa_check"):
            r["med_spa_check"] = med_spa_check(res)
        n = max(res["location_links"], res.get("location_mailboxes", 0))
        script_label = (not r.get("ownership_type")) or "Google listings share" in r.get(
            "chain_evidence", "") or "Website lists" in r.get("chain_evidence", "")
        if n >= 2 and script_label:
            new = "chain" if n >= 4 else "multi_location"
            rank = {"": 0, "multi_location": 1, "chain": 2}
            if rank.get(new, 0) > rank.get(r.get("ownership_type", ""), 0):
                r["ownership_type"] = new
                r["chain_evidence"] = f"Website lists {n} locations"
        changed += r != before
    return changed


def read_rows():
    with open(DATA_FILE, newline="") as f:
        return list(csv.DictReader(f))


def write_rows(rows):
    with open(CONFIG / "schema.csv", newline="") as f:
        columns = [r["column"] for r in csv.DictReader(f)]
    tmp = DATA_FILE.with_suffix(".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(DATA_FILE)


def main():
    ap = argparse.ArgumentParser(description="Politely crawl clinic websites.")
    ap.add_argument("--limit", type=int, help="crawl at most this many clinics")
    ap.add_argument("--names", help="comma-separated parts of clinic names to crawl")
    ap.add_argument("--refresh", action="store_true", help="re-crawl clinics already done")
    ap.add_argument("--deep", action="store_true",
                    help="re-read sites where no full name was found (up to 15 pages, once)")
    ap.add_argument("--max-sites", type=int,
                    help="stop after this many sites (default with --deep: 300)")
    ap.add_argument("--max-minutes", type=float,
                    help="start no new site after this many minutes (default with --deep: 60)")
    args = ap.parse_args()
    if args.deep:
        args.max_sites = args.max_sites or 300
        args.max_minutes = args.max_minutes or 60

    if not DATA_FILE.exists():
        sys.exit("data/discovered.csv not found — run scripts/discover_places.py first.")
    rows = read_rows()
    CRAWL_DIR.mkdir(parents=True, exist_ok=True)

    todo = [r for r in rows if r.get("domain")]  # own website only (not Vagaro, Instagram...)
    if args.names:
        parts = [p.strip().lower() for p in args.names.split(",") if p.strip()]
        todo = [r for r in todo if any(p in r["business_name"].lower() for p in parts)]
    if args.deep:
        def needs_deep(r):
            f = CRAWL_DIR / f"{r['place_id']}.json"
            if not f.exists() or (r.get("contact_first_name") and r.get("contact_last_name")):
                return False
            old = json.loads(f.read_text())
            return old.get("status") == "ok" and not old.get("deep")
        todo = [r for r in todo if needs_deep(r)]
    elif not args.refresh:
        def crawled(r):
            f = CRAWL_DIR / f"{r['place_id']}.json"
            # a file written only by another script (email sweep...) doesn't count as crawled
            return f.exists() and "status" in json.loads(f.read_text())
        todo = [r for r in todo if not crawled(r)]
    if args.limit:
        todo = todo[:args.limit]
    waiting = len(todo)
    if args.max_sites:
        todo = todo[:args.max_sites]

    print(f"\nCrawling {len(todo)} websites ({DELAY:g}s between pages on the same site)...")
    if len(todo) < waiting:
        print(f"Capped at {len(todo)} of {waiting} waiting; the next run continues the rest.")
    if args.max_minutes:
        print(f"Time cap: no new site is started after {args.max_minutes:g} minutes.")
    if not CONTACT:
        print("Tip: set CRAWLER_CONTACT_EMAIL in .env so site owners can reach you.\n")
    fetcher = PoliteFetcher()
    deadline = time.monotonic() + args.max_minutes * 60 if args.max_minutes else None

    def crawl_in_time(r):
        if deadline and time.monotonic() > deadline:
            return None   # time's up: left for the next run (nothing saved for this site)
        return crawl_clinic(r, fetcher, args.deep)

    done = left_for_later = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(crawl_in_time, r): r for r in todo}
        for fut in as_completed(futures):
            r = futures[fut]
            try:
                res = fut.result()
                if res is None:
                    left_for_later += 1
                    continue
            except Exception as e:  # one bad site must not stop the rest
                res = {"place_id": r["place_id"], "status": f"failed: {type(e).__name__}",
                       "personal_emails": [], "instagram": "", "medical_words": [],
                       "location_links": 0, "snippets": []}
            path = CRAWL_DIR / f"{r['place_id']}.json"
            if path.exists():      # keep what other scripts added (Facebook link, sweep...)
                prev = json.loads(path.read_text())
                for k, v in prev.items():
                    res.setdefault(k, v)
                have = {e["email"] for e in res.get("personal_emails", [])}
                res["personal_emails"] = res.get("personal_emails", []) + [
                    e for e in prev.get("personal_emails", []) if e["email"] not in have]
            path.write_text(json.dumps(res, indent=1))
            done += 1
            print(f"  {r['business_name'][:45]:45} {res['status']:<18} "
                  f"pages {len(res.get('pages', [])):>2} · snippets {len(res['snippets']):>2} · "
                  f"personal emails {len(res['personal_emails'])} · "
                  f"medical words {len(res['medical_words'])}")

    still_waiting = waiting - done
    print(f"\nThis run: {done} sites read"
          + (f", {left_for_later} not started (time cap)" if left_for_later else "")
          + (f". Still waiting for a later run: {still_waiting}." if still_waiting else "."))

    results = {}
    for f in CRAWL_DIR.glob("*.json"):
        res = json.loads(f.read_text())
        results[res["place_id"]] = res
    changed = apply_results(rows, results)
    write_rows(rows)
    print(f"\nUpdated {changed} rows in data/discovered.csv (blank cells only).")
    print(f"Crawled so far: {len(results)} of {sum(1 for r in rows if r.get('domain'))} "
          f"clinics with their own website.\nNext: python scripts/pick_contacts.py prepare\n")


if __name__ == "__main__":
    main()
