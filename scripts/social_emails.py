"""
Phase 4b — Public Instagram / Facebook business-profile emails via Apify (owner-approved
change to rule 5, 2026-11-17). Runs right after the clinic-website step.

    python scripts/social_emails.py --limit 50      # test batch (default 50)
    python scripts/social_emails.py --dry-run       # who would be looked up + estimated cost

Safeguards
  * Only the clinic's own PUBLIC BUSINESS profile (Instagram business accounts, Facebook
    pages) found on its website. Contact info only (email / bio / website link); nothing
    else is kept. Never the owner's accounts, logins or cookies — only the Apify API token.
  * Apify's official actors: apify~instagram-profile-scraper (emails written in the bio)
    and apify~facebook-pages-scraper (the page's listed email).
  * Hard stop below Apify's free $5/month: before every run it reads this month's Apify
    spend; it never starts a run that could push it over APIFY_MAX_MONTHLY_USD (default
    $4.50), and each run is capped with Apify's maxTotalChargeUsd. Spend per run is
    logged in logs/apify_spend.csv. Every profile answer is cached — never paid twice.
  * Generic addresses (info@, hello@ …) are rejected. A personal address that matches the
    decision-maker is queued for ONE verification by scripts/find_emails.py; other real
    staff addresses on the clinic's domain are kept only to learn the email format.
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date, datetime
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from crawl_websites import FREE_MAIL, classify_email  # noqa: E402
from find_emails import (PATTERNS, full_name, own_address, priority,  # noqa: E402
                         read_rows, write_rows)

PROJECT_DIR = Path(__file__).resolve().parent.parent
CRAWL_DIR = PROJECT_DIR / "data" / "crawl"
CACHE = PROJECT_DIR / "cache" / "apify"
SPEND_LOG = PROJECT_DIR / "logs" / "apify_spend.csv"
API = "https://api.apify.com/v2"
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

ACTORS = {  # free-plan prices from Apify's store pages (Nov 2026), with a safety margin
    "instagram": {"id": "apify~instagram-profile-scraper", "usd_each": 0.0026},
    "facebook": {"id": "apify~facebook-pages-scraper", "usd_each": 0.012},
}
MARGIN = 1.3
OPEN = {"", "not_found", "unknown", "not_checked"}


class SpendLimit(Exception):
    pass


# ---------- Apify ----------

class Apify:
    def __init__(self, token, cap):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"
        self.cap = cap
        self.spent_this_run = 0.0

    def month_spend(self):
        r = self.s.get(f"{API}/users/me/limits", timeout=30)
        if r.status_code in (401, 403):
            raise SpendLimit("Apify token refused")
        d = r.json().get("data", {})
        used = float(d.get("current", {}).get("monthlyUsageUsd") or 0)
        limit = float(d.get("limits", {}).get("maxMonthlyUsageUsd") or 5)
        return used, min(limit, self.cap)

    def run(self, platform, items):
        """One batched run. Returns (list of result dicts, usd charged)."""
        actor = ACTORS[platform]
        used, cap = self.month_spend()
        est = round(len(items) * actor["usd_each"] * MARGIN, 4)
        if used + est > cap:
            raise SpendLimit(f"Apify spend this month ${used:.2f}; this {platform} batch "
                             f"(~${est:.2f}) would pass the ${cap:.2f} safety cap")
        body = ({"usernames": items} if platform == "instagram"
                else {"startUrls": [{"url": u} for u in items]})
        r = self.s.post(f"{API}/actors/{actor['id']}/runs", json=body, timeout=60,
                        params={"maxTotalChargeUsd": max(est, 0.05)})
        if r.status_code >= 400:
            raise SpendLimit(f"Apify refused the {platform} run ({r.status_code})")
        run = r.json()["data"]
        run_id, dataset = run["id"], run["defaultDatasetId"]
        for _ in range(120):                          # up to ~20 minutes
            st = self.s.get(f"{API}/actor-runs/{run_id}", timeout=30).json()["data"]
            if st["status"] in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
                break
            time.sleep(10)
        items_out = self.s.get(f"{API}/datasets/{dataset}/items", timeout=60,
                               params={"format": "json", "clean": "true"}).json()
        time.sleep(10)                                # Apify: costs settle after ~10s
        st = self.s.get(f"{API}/actor-runs/{run_id}", timeout=30).json()["data"]
        usd = float(st.get("usageTotalUsd") or 0)
        self.spent_this_run += usd
        log_spend(platform, len(items), run_id, st.get("status"), usd, used + usd)
        return items_out, usd


def log_spend(platform, n, run_id, status, usd, month_total):
    SPEND_LOG.parent.mkdir(exist_ok=True)
    new = not SPEND_LOG.exists()
    with open(SPEND_LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "platform", "profiles", "run_id", "status", "usd",
                        "month_total_usd"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), platform, n, run_id,
                    status, f"{usd:.4f}", f"{month_total:.4f}"])


# ---------- profiles ----------

def ig_handle(url):
    m = re.search(r"instagram\.com/([A-Za-z0-9_.]{2,30})", url or "")
    return m.group(1).lower().rstrip(".") if m else ""


def cache_path(platform, key):
    return CACHE / platform / (hashlib.sha256(key.lower().encode()).hexdigest()[:24] + ".json")


def trim(platform, item):
    """Keep contact info only."""
    if platform == "instagram":
        bio = item.get("biography") or ""
        extra = [item.get(k) for k in ("businessEmail", "publicEmail", "public_email", "email")]
        return {"key": (item.get("username") or "").lower(),
                "business": bool(item.get("isBusinessAccount")),
                "private": bool(item.get("private")), "bio": bio,
                "website": item.get("externalUrl") or "",
                "emails": sorted({e.lower() for e in EMAIL_RE.findall(bio) + [x for x in extra if x]})}
    text = " ".join(filter(None, [item.get("intro") or "",
                                  ((item.get("about_me") or {}).get("text") or "")]))
    emails = EMAIL_RE.findall(text) + ([item["email"]] if item.get("email") else [])
    return {"key": (item.get("facebookUrl") or item.get("pageUrl") or "").lower(),
            "business": True, "private": False, "bio": text[:500],
            "website": item.get("website") or "",
            "emails": sorted({e.lower() for e in emails})}


def fetch(apify, platform, keys, report):
    """Cached first; one batched Apify run for the rest."""
    out, todo = {}, []
    for k in keys:
        p = cache_path(platform, k)
        if p.exists():
            out[k] = json.loads(p.read_text())
        else:
            todo.append(k)
    if todo and apify:
        items, usd = apify.run(platform, todo)
        report["usd"][platform] += usd
        got = {}
        for it in items:
            t = trim(platform, it)
            got[t["key"]] = t
        for k in todo:
            t = got.get(k.lower()) or next((v for kk, v in got.items()
                                             if kk and (kk in k.lower() or k.lower() in kk)), None)
            t = t or {"key": k, "business": False, "private": False, "bio": "",
                      "website": "", "emails": [], "missing": True}
            p = cache_path(platform, k)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(t))
            out[k] = t
    return out


# ---------- main ----------

def load_crawl(pid):
    f = CRAWL_DIR / f"{pid}.json"
    return json.loads(f.read_text()) if f.exists() else {"place_id": pid, "personal_emails": []}


def matches_person(email, row):
    """On the clinic's domain: first OR last name in the address. On Gmail/Yahoo etc.:
    BOTH first and last name, so a random personal address is never pinned on them."""
    f, fl, l = full_name(row)
    local = re.sub(r"[^a-z]", "", email.split("@")[0])
    if email.split("@")[-1] in FREE_MAIL:
        return len(f) >= 2 and len(l) >= 2 and f in local and l in local
    # clinic's own domain, or another business domain the clinic uses for email
    # (e.g. jane@otherbrand.com for exampleclinic.com)
    return (len(f) >= 3 and f in local) or (len(l) >= 3 and l in local)


def main():
    ap = argparse.ArgumentParser(description="Public Instagram/Facebook business emails via Apify.")
    ap.add_argument("--limit", type=int, default=50, help="clinics in this batch (default 50)")
    ap.add_argument("--dry-run", action="store_true", help="show who and estimated cost; no runs")
    ap.add_argument("--instagram", action="store_true",
                    help="also read Instagram profiles (off by default: the test found ~nothing)")
    ap.add_argument("--from-cache", action="store_true",
                    help="re-process already-fetched profiles only (free, no Apify runs)")
    args = ap.parse_args()

    rows = read_rows()
    todo = []
    for r in sorted(rows, key=priority):
        if not (r.get("contact_first_name") and r.get("contact_last_name") and r.get("domain")):
            continue
        allowed = OPEN | ({"catch_all"} if args.from_cache else set())
        if r.get("ready_to_send") == "YES" or r.get("email_status", "") not in allowed:
            continue
        if r.get("email") and r.get("email_status") == "not_checked":
            continue          # already has an address waiting for its one verification
        crawl = load_crawl(r["place_id"])
        ig = ig_handle(r.get("instagram_url")) if args.instagram else ""
        fb = crawl.get("facebook_url", "")
        if not (ig or fb):
            continue
        if args.from_cache:
            if not crawl.get("social_checked"):
                continue
        elif crawl.get("social_checked"):
            continue
        todo.append((r, ig, fb))
        if len(todo) >= args.limit:
            break
    igs = sorted({ig for _, ig, _ in todo if ig})
    fbs = sorted({fb for _, _, fb in todo if fb})
    new_ig = [k for k in igs if not cache_path("instagram", k).exists()]
    new_fb = [k for k in fbs if not cache_path("facebook", k).exists()]
    est = len(new_ig) * ACTORS["instagram"]["usd_each"] + len(new_fb) * ACTORS["facebook"]["usd_each"]
    print(f"\n{len(todo)} clinics: {len(igs)} Instagram profiles ({len(new_ig)} new), "
          f"{len(fbs)} Facebook pages ({len(new_fb)} new). Estimated cost ≈ ${est:.2f}.")
    if args.dry_run:
        for r, ig, fb in todo:
            print(f"  {r['business_name'][:38]:38} IG: {ig or '-':28} FB: {fb.split('.com/')[-1] if fb else '-'}")
        print()
        return

    token = os.getenv("APIFY_API_TOKEN", "").strip()
    if args.from_cache:
        token = token or "unused"
    if not token:
        sys.exit("APIFY_API_TOKEN is empty in .env — add it first.")
    cap = float(os.getenv("APIFY_MAX_MONTHLY_USD") or 4.50)
    apify = Apify(token, min(cap, 4.99))
    report = {"usd": Counter()}
    stopped = None
    try:
        used, c = apify.month_spend()
        print(f"Apify spend this month so far: ${used:.2f} (safety cap ${c:.2f})\n")
    except (SpendLimit, requests.RequestException) as e:
        sys.exit(f"Stopped: {e}")

    results = {"instagram": {}, "facebook": {}}
    for platform, keys in (("instagram", igs), ("facebook", fbs)):
        try:
            results[platform] = fetch(None if args.from_cache else apify, platform, keys, report)
        except (SpendLimit, requests.RequestException, KeyError, ValueError) as e:
            stopped = f"{platform}: {e}"
            results[platform] = fetch(None, platform, keys, report)   # cached ones only
            break

    stats = Counter()
    by_id = {r["place_id"]: r for r in rows}
    for r, ig, fb in todo:
        crawl = load_crawl(r["place_id"])
        got_any = False
        new_domain = False
        for platform, key in (("instagram", ig), ("facebook", fb)):
            res = results[platform].get(key) if key else None
            if res is None:
                continue
            stats[f"{platform}_profiles"] += 1
            if not res.get("business") or res.get("private"):
                stats[f"{platform}_not_business"] += 1
                continue
            if res["emails"]:
                stats[f"{platform}_with_email"] += 1
            for e in res["emails"]:
                stats["emails_total"] += 1
                # generic vs personal judged on the address itself, whatever its domain
                kind = classify_email(e, e.split("@")[-1], r["business_name"])
                if kind == "generic":
                    stats["generic"] += 1
                    dom = e.split("@")[-1]
                    site = r["domain"]
                    if (dom not in FREE_MAIL and dom != site and not dom.endswith("." + site)
                            and not site.endswith("." + dom)):
                        hints = crawl.setdefault("email_domains", [])
                        if dom not in [h["domain"] for h in hints]:
                            hints.append({"domain": dom, "from": e, "found_by": platform})
                            new_domain = True
                            stats["generic_new_domain"] += 1
                    continue
                if kind != "personal":
                    stats["junk"] += 1
                    continue
                stats["personal"] += 1
                on_site_domain = classify_email(e, r["domain"], r["business_name"]) == "personal"
                if not on_site_domain and not matches_person(e, r):
                    stats["personal_other_domain"] += 1     # someone else's address
                    continue
                if not on_site_domain:
                    stats["alt_domain_match"] += 1
                known = {x["email"] for x in crawl.get("personal_emails", [])}
                if e not in known and on_site_domain:
                    crawl.setdefault("personal_emails", []).append(
                        {"email": e, "url": key, "found_by": platform})
                if (own_address([e], r) == e or matches_person(e, r)) and not got_any:
                    got_any = True
                    row = by_id[r["place_id"]]
                    if row.get("email_source", "") in ("", "website", "site_pattern",
                                                       "pattern_guess", "manual"):
                        row.update(email=e, email_source=platform, email_status="not_checked",
                                   email_checked_on="", ready_to_send="NO")
                        stats["decision_maker"] += 1
        # new staff addresses → let the waterfall re-learn this domain's format
        row = by_id[r["place_id"]]
        if (not got_any and any(x.get("found_by") in ("instagram", "facebook")
                                for x in crawl.get("personal_emails", []))
                and row.get("email_status") in ("not_found", "unknown")):
            row["email_checked_on"] = ""
            stats["requeued_for_pattern"] += 1
        # generic address revealed the clinic's real email domain → redo its ONE guess there
        if (new_domain and not got_any and row.get("ready_to_send") != "YES"
                and row.get("email_source", "") in ("", "website", "site_pattern", "pattern_guess")
                and row.get("email_status") in ("not_found", "unknown", "catch_all")):
            row.update(email="", email_source="", email_status="", email_checked_on="")
            stats["requeued_alt_domain"] += 1
        if not stopped or results["instagram"].get(ig) or results["facebook"].get(fb):
            crawl["social_checked"] = date.today().isoformat()
        (CRAWL_DIR / f"{r['place_id']}.json").write_text(json.dumps(crawl, indent=1))
    write_rows(rows)

    print("— Apify report —")
    print(f"Clinics in batch: {len(todo)}")
    print(f"Instagram: {stats['instagram_profiles']} profiles read, "
          f"{stats['instagram_not_business']} skipped (not a public business account), "
          f"{stats['instagram_with_email']} showed an email")
    print(f"Facebook:  {stats['facebook_profiles']} pages read, "
          f"{stats['facebook_with_email']} showed an email")
    print(f"Emails found: {stats['emails_total']} → personal {stats['personal']}, "
          f"generic {stats['generic']} (rejected)"
          + (f", unreadable {stats['junk']}" if stats['junk'] else ""))
    if stats["alt_domain_match"]:
        print(f"  of the personal ones, {stats['alt_domain_match']} matched the decision-maker's "
              f"name on another email domain the clinic uses (accepted)")
    if stats["generic_new_domain"]:
        print(f"Generic addresses that revealed a DIFFERENT email domain: "
              f"{stats['generic_new_domain']} → firstname@ that domain will get the ONE "
              f"verification ({stats['requeued_alt_domain']} earlier results re-queued)")
    if stats["personal_other_domain"]:
        print(f"  of the personal ones, {stats['personal_other_domain']} were on another "
              f"company's domain (ignored)")
    print(f"Decision-maker's own email found: {stats['decision_maker']} "
          f"(queued for ONE verification by find_emails.py)")
    print(f"Other staff addresses that teach the email format: re-queued "
          f"{stats['requeued_for_pattern']} clinics")
    print(f"Apify credits used this run: ${sum(report['usd'].values()):.2f} "
          f"(Instagram ${report['usd']['instagram']:.2f}, Facebook ${report['usd']['facebook']:.2f})")
    try:
        used, c = apify.month_spend()
        print(f"Apify spend this month: ${used:.2f} of the ${c:.2f} safety cap")
    except Exception:
        pass
    if stopped:
        print(f"\nStopped early: {stopped}")
    print()


if __name__ == "__main__":
    main()
