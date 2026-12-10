"""
Phase 2 — Find med spas with the official Google Places API (Text Search).

    python scripts/discover_places.py --dry-run   # shows the plan, makes NO calls, free
    python scripts/discover_places.py             # real run (paid calls, capped)

What it does
  * Searches every line of config/search_terms.txt in every city of config/cities.csv
    ("med spa in Austin, TX"), up to 3 pages of 20 results each.
  * Every Google response is saved in cache/places/, so re-running never pays twice.
  * Stops cleanly at MAX_PLACES_CALLS_PER_RUN (from .env) or at the Google free-trial
    daily cap (budget.GoogleTrial: credit lasts >= 60 days, hard stop at 90% used),
    whichever is lower. Run again (e.g. tomorrow) to continue.
  * Removes duplicates by Google place_id and by website domain.
  * Flags "multi_location" (2-3 listings share a website) and "chain" (4+ listings,
    or a name in config/known_chains.txt).
  * Skips permanently/temporarily closed places and places outside the searched state.
  * Never asks Google for phone numbers.

Output
  data/discovered.csv     one row per clinic, using the columns in config/schema.csv.
                          Existing rows are never changed, except blank cells being filled.
  data/discovery_raw.csv  every listing seen (incl. duplicates), with Google's category,
                          rating and review count, for checking search quality.
"""

import argparse
import csv
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
from budget import BudgetReached, CallBudget, GoogleTrial  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG = PROJECT_DIR / "config"
CACHE_DIR = PROJECT_DIR / "cache" / "places"
OUT_FILE = PROJECT_DIR / "data" / "discovered.csv"
RAW_FILE = PROJECT_DIR / "data" / "discovery_raw.csv"
CALL_LOG = PROJECT_DIR / "logs" / "places_calls.log"
SAMPLE_FILE = PROJECT_DIR / "data" / "phase1_sample.csv"

load_dotenv(PROJECT_DIR / ".env")

URL = "https://places.googleapis.com/v1/places:searchText"
# websiteUri / rating / userRatingCount put this in Google's "Text Search Enterprise"
# price tier. No phone fields are requested, ever.
FIELD_MASK = ",".join([
    "places.id", "places.displayName", "places.formattedAddress", "places.websiteUri",
    "places.businessStatus", "places.primaryType", "places.types",
    "places.rating", "places.userRatingCount", "nextPageToken",
])
USD_PER_CALL = 0.035   # approx. list price for Text Search Enterprise, before free allowance
MAX_PAGES = 3          # Google returns at most 60 results (3 pages of 20) per search

# 2-3 listings sharing a website = "multi_location" (often still owner-run);
# this many or more, or a name in config/known_chains.txt = "chain".
CHAIN_MIN_LISTINGS = 4
LISTINGS_NOTE = "Google listings share this website"
KNOWN_CHAIN_NOTE = "Name matches config/known_chains.txt"


def is_script_evidence(text):
    return bool(text) and (LISTINGS_NOTE in text or text == KNOWN_CHAIN_NOTE)


RAW_COLUMNS = ["place_id", "business_name", "formatted_address", "website", "domain",
               "business_status", "primary_type", "types", "rating", "review_count",
               "search_query", "page", "seen_on"]


# ---------- settings ----------

def read_list(path):
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.strip().startswith("#")]


def schema_columns():
    with open(CONFIG / "schema.csv", newline="") as f:
        return [row["column"] for row in csv.DictReader(f)]


def load_cities():
    with open(CONFIG / "cities.csv", newline="") as f:
        return [(r["city"].strip(), r["state"].strip().upper())
                for r in csv.DictReader(f) if r.get("city", "").strip()]


# ---------- helpers ----------

def plain(text):
    """Lower-case and straighten curly quotes so names compare reliably."""
    return (text or "").lower().replace("’", "'").replace("‘", "'")


def domain_of(url):
    host = urlparse(url if "://" in url else "http://" + url).netloc.lower()
    host = host.split(":")[0]
    return host[4:] if host.startswith("www.") else host


def is_platform(domain, platforms):
    return any(domain == p or domain.endswith("." + p) for p in platforms)


def split_address(address):
    """'123 Main St, Austin, TX 78701, USA' -> ('Austin', 'TX')"""
    parts = [p.strip() for p in (address or "").split(",")]
    if parts and parts[-1] in ("USA", "United States"):
        parts = parts[:-1]
    if len(parts) < 2:
        return "", ""
    state = parts[-1].split()[0] if parts[-1].split() else ""
    return parts[-2], state.upper()


def cache_path(query, page):
    key = hashlib.sha256(f"{FIELD_MASK}|{query}|{page}".encode()).hexdigest()[:24]
    return CACHE_DIR / f"{key}.json"


def log_call(query, page, status):
    CALL_LOG.parent.mkdir(exist_ok=True)
    with open(CALL_LOG, "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')}\t{status}\t{query}\tpage {page}\n")


def fetch_page(query, page, page_token, api_key, budget):
    """Returns (response_dict, was_cached). Raises BudgetReached when the cap is hit."""
    path = cache_path(query, page)
    if path.exists():
        return json.loads(path.read_text()), True

    budget.spend()  # counts the call BEFORE making it; raises if over the cap
    body = {"textQuery": query, "pageSize": 20, "regionCode": "us"}
    if page_token:
        body["pageToken"] = page_token
    resp = requests.post(URL, json=body, timeout=30, headers={
        "X-Goog-Api-Key": api_key, "X-Goog-FieldMask": FIELD_MASK,
        "Content-Type": "application/json"})
    if resp.status_code != 200:
        log_call(query, page, f"ERROR {resp.status_code}")
        try:
            msg = resp.json().get("error", {}).get("message", "")
        except ValueError:
            msg = resp.text[:200]
        raise RuntimeError(f"Google returned an error ({resp.status_code}): {msg}")
    data = resp.json()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1))
    log_call(query, page, "PAID")
    return data, False


# ---------- files ----------

def read_csv(path):
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, columns, rows):
    path.parent.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)  # swap in only once fully written


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(description="Find med spas via Google Places Text Search.")
    ap.add_argument("--dry-run", action="store_true", help="show the plan only; no calls")
    args = ap.parse_args()

    cities = load_cities()
    terms, niche_of = [], {}
    for line in read_list(CONFIG / "search_terms.txt"):
        term, _, niche = (x.strip() for x in line.partition("|"))
        terms.append(term)
        niche_of[term] = niche or "med_spa"
    platforms = read_list(CONFIG / "website_platforms.txt")
    chains = [plain(c) for c in read_list(CONFIG / "known_chains.txt")]
    queries = [(f"{t} in {c}, {s}", c, s) for c, s in cities for t in terms]
    niche_for_query = {f"{t} in {c}, {s}": niche_of[t] for c, s in cities for t in terms}

    if args.dry_run:
        not_cached = sum(1 for q, _, _ in queries for p in range(1, MAX_PAGES + 1)
                         if not cache_path(q, p).exists())
        trial = GoogleTrial(USD_PER_CALL)
        cap = min(int(os.getenv("MAX_PLACES_CALLS_PER_RUN", 200)), trial.allowed_now())
        worst = min(not_cached, cap)
        print(trial.status())
        print(f"\nDRY RUN — no calls made.\n\n{len(cities)} cities x {len(terms)} search terms "
              f"= {len(queries)} searches:")
        for q, _, _ in queries[:12]:
            print("   ", q)
        if len(queries) > 12:
            print(f"    ... and {len(queries) - 12} more")
        print(f"\nAt most {MAX_PAGES} pages per search. Pages not cached yet: {not_cached}.")
        print(f"Calls allowed right now (trial daily cap and .env cap): {cap}.")
        print(f"Days to search everything at the daily cap: "
              f"{-(-not_cached // max(trial.daily_calls, 1))} (fewer, since small searches stop "
              f"after page 1).")
        print(f"Worst case this run: {worst} paid calls ≈ ₹{worst * trial.inr_per_call:,.0f} "
              f"(${worst * USD_PER_CALL:.2f}) at list "
              f"price, before Google's free monthly allowance.\n"
              f"(Searches with fewer than 20 results stop after page 1, so usually fewer.)\n")
        return

    api_key = (os.getenv("GOOGLE_PLACES_API_KEY") or "").strip()
    if not api_key:
        sys.exit("GOOGLE_PLACES_API_KEY is empty in .env — add it first.")

    budget = CallBudget("places_text_search_enterprise", "MAX_PLACES_CALLS_PER_RUN",
                        200, USD_PER_CALL)
    trial = GoogleTrial(USD_PER_CALL)
    budget.max_calls = min(budget.max_calls, trial.allowed_now())
    print("\n" + trial.status())
    if budget.max_calls == 0:
        print("Today's Google cap is used up (or the trial hard stop is reached). "
              "Nothing to do — the next run continues.\n")
        return
    columns = schema_columns()
    rows = read_csv(OUT_FILE)
    raw = read_csv(RAW_FILE)
    raw_seen = {(r["place_id"], r["search_query"]) for r in raw}
    known_ids = {r["place_id"] for r in rows if r.get("place_id")}
    known_domains = {r["domain"] for r in rows if r.get("domain")}
    added = skipped_closed = skipped_area = dupes = 0
    stopped_early = None
    today = date.today().isoformat()

    print(f"\nSearching {len(queries)} queries...\n")
    try:
        for query, city, state in queries:
            # Start a new search only with room for all its pages: Google's page links
            # expire, so a search cut in half today can't be finished tomorrow.
            if not cache_path(query, 1).exists() and budget.max_calls - budget.used < MAX_PAGES:
                raise BudgetReached("Today's cap is nearly used — stopping before a new "
                                    "search so none is left half-done. The next run continues.")
            token = None
            for page in range(1, MAX_PAGES + 1):
                try:
                    data, cached = fetch_page(query, page, token, api_key, budget)
                except RuntimeError as e:
                    if page > 1:  # usually an expired page token on a resumed run
                        print(f"    {query} · page {page}: skipped ({e})")
                        break
                    raise
                places = data.get("places", [])
                print(f"  {query:<40} page {page}: {len(places):>2} places "
                      f"{'(cached, free)' if cached else '(paid)'}")

                for p in places:
                    pid = p.get("id", "")
                    name = (p.get("displayName") or {}).get("text", "")
                    address = p.get("formattedAddress", "")
                    website = p.get("websiteUri", "")
                    dom = domain_of(website) if website else ""
                    if (pid, query) not in raw_seen:
                        raw_seen.add((pid, query))
                        raw.append(dict(place_id=pid, business_name=name,
                                        formatted_address=address, website=website,
                                        domain=dom,
                                        business_status=p.get("businessStatus", ""),
                                        primary_type=p.get("primaryType", ""),
                                        types="|".join(p.get("types", [])),
                                        rating=p.get("rating", ""),
                                        review_count=p.get("userRatingCount", ""),
                                        search_query=query, page=page, seen_on=today))

                    if p.get("businessStatus", "OPERATIONAL") != "OPERATIONAL":
                        skipped_closed += 1
                        continue
                    found_city, found_state = split_address(address)
                    if found_state and found_state != state:
                        skipped_area += 1
                        continue
                    own_domain = dom if dom and not is_platform(dom, platforms) else ""
                    if pid in known_ids or (own_domain and own_domain in known_domains):
                        dupes += 1
                        continue

                    row = {c: "" for c in columns}
                    row.update(place_id=pid, business_name=name, address=address,
                               city=found_city or city, state=found_state or state,
                               website=website, domain=own_domain,
                               email_status="not_found", ready_to_send="NO",
                               source="google_places", date_added=today,
                               niche=niche_for_query.get(query, "med_spa"))
                    if "instagram.com" in dom:
                        row["instagram_url"] = website
                    rows.append(row)
                    known_ids.add(pid)
                    if own_domain:
                        known_domains.add(own_domain)
                    added += 1

                token = data.get("nextPageToken")
                if not token:
                    break
    except BudgetReached as e:
        stopped_early = str(e)
    except (RuntimeError, requests.RequestException) as e:
        stopped_early = f"Stopped: {e}"
    finally:
        # ---- chain / multi-location flags ----
        # Only cells that are blank or were set by this script are (re)calculated, so
        # counts stay current as more listings are found. Anything else is never touched.
        listings_per_domain = Counter()
        for pid, dom in {(r["place_id"], r["domain"]) for r in raw if r["domain"]}:
            if not is_platform(dom, platforms):
                listings_per_domain[dom] += 1
        for r in rows:
            if r.get("ownership_type") and not is_script_evidence(r.get("chain_evidence")):
                continue
            n = listings_per_domain.get(r.get("domain", ""), 0)
            brand = any(c in plain(r.get("business_name")) for c in chains)
            if brand:
                kind, why = "chain", KNOWN_CHAIN_NOTE
            elif n >= CHAIN_MIN_LISTINGS:
                kind, why = "chain", f"{n} {LISTINGS_NOTE}"
            elif n >= 2:
                kind, why = "multi_location", f"{n} {LISTINGS_NOTE}"
            else:
                kind, why = "", ""
            r["ownership_type"], r["chain_evidence"] = kind, why

        write_csv(OUT_FILE, columns, rows)
        write_csv(RAW_FILE, RAW_COLUMNS, raw)
        budget.write_log()
        trial.write_log(budget.used)

    # ---- summary ----
    print(f"\nNew clinics added: {added}   (total in file: {len(rows)})")
    print(f"Skipped — duplicates: {dupes}, closed: {skipped_closed}, "
          f"outside searched state: {skipped_area}")
    print(f"Flagged — chains: {sum(r.get('ownership_type') == 'chain' for r in rows)}, "
          f"multi-location: {sum(r.get('ownership_type') == 'multi_location' for r in rows)}")
    print(budget.summary())
    print(GoogleTrial(USD_PER_CALL).status())   # recounted: includes this run

    sample = read_csv(SAMPLE_FILE)
    if sample:
        found = {r["domain"] for r in rows}
        print("\nYour hand-collected clinics:")
        for s in sample:
            hit = s["domain"] and s["domain"] in found
            print(f"  {'FOUND    ' if hit else 'not found'}  {s['business_name']}")

    print(f"\nSaved: {OUT_FILE.relative_to(PROJECT_DIR)} and "
          f"{RAW_FILE.relative_to(PROJECT_DIR)}")
    if stopped_early:
        print(f"\n{stopped_early}")
    print()


if __name__ == "__main__":
    main()
