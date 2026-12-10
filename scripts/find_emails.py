"""
Phase 4 — Free-first email waterfall. Finds each decision-maker's personal email from the
cheapest source first and verifies ONE best address per person.

    python scripts/find_emails.py --dry-run --limit 20   # shows the plan; uses nothing
    python scripts/find_emails.py --limit 20             # real run
    python scripts/find_emails.py --recheck              # also retry earlier "not found"/"unknown"

Waterfall (stops at the first source that gives an address):
  0. Skip: no mail server (DNS) or no full name.
  1. Clinic website (crawl + sweep), free: the person's own address, or the domain's
     format learned from any real staff address → one pattern-based address.
  1b. Public Instagram / Facebook business profiles via Apify (scripts/social_emails.py,
     run separately, capped under $5/month): their addresses join step 1's clues.
  2. Free tiers of finder tools, in config/free_tiers.csv order (Prospeo, Hunter, Tomba,
     Lusha — only those with keys in .env and credits left this month). If a tool says
     the domain is catch-all → stop, mark NO, no verification credit spent.
  3. Nothing found → one best guess: first@domain (every valid hit so far used it).
Then ONE verification: Reoon (20 free/day) → the other free verifiers in the order of
config/verifiers.csv (daily-reset first, then monthly, then one-time credits; see
scripts/verifiers.py). When every API verifier is used up, the best guess is saved as
"not_checked" for the nightly manual CSV upload (scripts/manual_verify.py).

Rules: ready_to_send = YES only when the verifier says valid ("safe"). Catch-all,
unknown, risky, role-based (info@…), disposable = NO. Generic addresses are never used.
Every answer is cached; credits per tool are tracked in data/credits.json; every check
is logged in data/email_checks.csv. Only blank / script-set cells are filled.
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
from datetime import date, datetime
from pathlib import Path

import dns.resolver
import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
from budget import BudgetReached, CallBudget  # noqa: E402
from crawl_websites import classify_email  # noqa: E402
from finders import (Credits, ToolUnavailable, cached,  # noqa: E402
                     finder_order)
from verifiers import VerifierPool  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_DIR / ".env")
DATA_FILE = PROJECT_DIR / "data" / "discovered.csv"
HINTS_FILE = PROJECT_DIR / "data" / "email_pattern_hints.csv"
CHECK_LOG = PROJECT_DIR / "data" / "email_checks.csv"
CRAWL_DIR = PROJECT_DIR / "data" / "crawl"
RAW_FILE = PROJECT_DIR / "data" / "discovery_raw.csv"
CACHE = PROJECT_DIR / "cache" / "reoon"
VERIFY_CACHE = PROJECT_DIR / "cache" / "verifiers"   # answers from the other verifiers
DOMAIN_STATUS = PROJECT_DIR / "data" / "domain_status.json"   # catch-all domains, remembered
FINDER_TRUST_DAYS = 30   # a finder tool's own "valid" check counts if it is this recent
MX_CACHE = PROJECT_DIR / "cache" / "mx"

VERIFY_URL = "https://emailverifier.reoon.com/api/v1/verify"
BALANCE_URL = "https://emailverifier.reoon.com/api/v1/check-account-balance/"
USD_PER_CHECK = 0.0012       # ~$12 per 10,000 after the free monthly credits
THREADS = 3                  # Reoon asks for no more than 5 at once
# Data from the first 62 clinics: every valid email was found on guess #1 and guesses
# 4-5 never paid off. Owner rule (2026-11-18): verify ONE best guess per person, never more.
MAX_GUESSES = 1
OPEN_STATUSES = {"", "not_found", "not_checked"}   # rows we may (re)work
SCRIPT_SOURCES = {"", "website", "site_pattern", "pattern_guess", "instagram", "facebook",
                  "hunter", "tomba", "prospeo", "lusha", "manual"}
TOOL_GAP = {"tomba": 1.2, "lusha": 2.0}   # seconds between calls (free-plan rate limits)

KNOWN_STATUSES = {"safe", "invalid", "disabled", "disposable", "inbox_full", "catch_all",
                  "role_account", "spamtrap", "unknown"}
# Anything else (e.g. an "out of credits" reply) stops the run and is never cached.

lock = threading.Lock()


# ---------- names → guesses ----------

def ascii_lower(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return s.lower().strip()


def name_parts(first, last):
    f = re.sub(r"[^a-z]", "", ascii_lower(first).split()[0]) if first.strip() else ""
    fl = re.sub(r"[^a-z]", "", ascii_lower(first))            # "Mary Rose" → maryrose
    l_full = re.sub(r"[^a-z-]", "", ascii_lower(last).replace(" ", ""))
    l = l_full.replace("-", "")
    return f, fl, l, l_full


PATTERNS = {
    "first": lambda f, l: f,
    "first.last": lambda f, l: f"{f}.{l}" if l else "",
    "flast": lambda f, l: f"{f[0]}{l}" if l and f else "",
    "firstlast": lambda f, l: f"{f}{l}" if l else "",
    "last": lambda f, l: l,
    "first_last": lambda f, l: f"{f}_{l}" if l else "",
    "firstl": lambda f, l: f"{f}{l[0]}" if l else "",
    "f.last": lambda f, l: f"{f[0]}.{l}" if l and f else "",
}
DEFAULT_ORDER = ["first", "first.last", "flast", "firstlast", "last"]


def detect_pattern(local, staff_names):
    """Given e.g. 'anita' and staff ['Anita Falkenberg'], return 'first'."""
    for full in staff_names:
        bits = full.split()
        if len(bits) < 2:
            continue
        f, _, l, _ = name_parts(bits[0], bits[-1])
        for name, make in PATTERNS.items():
            if f and make(f, l) and make(f, l) == local:
                return name
    return None


def guesses_for(row, hint_patterns):
    f, fl, l, l_full = name_parts(row["contact_first_name"], row["contact_last_name"])
    if not f:
        return []
    order = list(dict.fromkeys(hint_patterns + DEFAULT_ORDER))
    out = []
    for p in order:
        local = PATTERNS[p](f, l)
        if local:
            out.append(local)
    if fl != f:
        out.insert(1, fl)                       # double first names
    if l_full != l and l_full:
        out.append(f"{f}.{l_full}")             # keep the hyphen version too
    domain = row["domain"]
    return list(dict.fromkeys(f"{x}@{domain}" for x in out))[:MAX_GUESSES]


def staff_names(row):
    names = [f"{row['contact_first_name']} {row['contact_last_name']}"]
    for part in (row.get("other_staff") or "").split(";"):
        nm = re.sub(r"\(.*?\)", "", part).split(",")[0].replace("Dr.", "").strip()
        if nm:
            names.append(nm)
    return names


def load_hint_patterns(rows):
    """Learn each domain's format from personal staff emails seen on its website."""
    by_id = {r["place_id"]: r for r in rows}
    found = {}
    if HINTS_FILE.exists():
        for h in csv.DictReader(open(HINTS_FILE)):
            r = by_id.get(h["place_id"])
            if not r or not h["email"].endswith("@" + r["domain"]):
                continue
            p = detect_pattern(h["email"].split("@")[0], staff_names(r))
            if p:
                found.setdefault(r["domain"], []).append(p)
    return {d: list(dict.fromkeys(ps)) for d, ps in found.items()}


def infer_shape(local):
    """Guess a format from an address whose owner we can't name (e.g. jenny@)."""
    if re.fullmatch(r"[a-z]{2,15}", local):
        return "first"
    if re.fullmatch(r"[a-z]{2,15}\.[a-z]{2,20}", local):
        return "first.last"
    if re.fullmatch(r"[a-z]{2,15}_[a-z]{2,20}", local):
        return "first_last"
    return None


def domain_emails(row):
    """Real addresses on the clinic's own domain found by the crawler + email sweep."""
    out = []
    f = CRAWL_DIR / f"{row['place_id']}.json"
    if f.exists():
        for e in json.loads(f.read_text()).get("personal_emails", []):
            # re-check with today's generic list (older crawls used an older list)
            if e["email"].endswith("@" + row["domain"]) and personal(e["email"], row):
                out.append(e["email"])
    return list(dict.fromkeys(out))



def email_domain(row):
    """The clinic's real email domain: a different domain seen in its own public
    addresses (e.g. info@example-clinic.com), else its website domain."""
    f = CRAWL_DIR / f"{row['place_id']}.json"
    if f.exists():
        hints = json.loads(f.read_text()).get("email_domains") or []
        if hints:
            return hints[0]["domain"]
    return row["domain"]


def full_name(row):
    f, fl, l, _ = name_parts(row["contact_first_name"], row["contact_last_name"])
    return f, fl, l


def pattern_from(emails, row):
    """(pattern, reason) learned from real addresses on the domain, else (None, '')."""
    for e in emails:
        p = detect_pattern(e.split("@")[0], staff_names(row))
        if p:
            return p, f"format learned from {e.split('@')[0]}@"
    for e in emails:
        p = infer_shape(e.split("@")[0])
        if p:
            return p, f"format inferred from {e.split('@')[0]}@"
    return None, ""


def own_address(emails, row):
    f, fl, l = full_name(row)
    mine = {PATTERNS[p](f, l) for p in PATTERNS if PATTERNS[p](f, l)} | {fl}
    return next((e for e in emails if e.split("@")[0] in mine), None)


def site_candidate(row, hint_patterns):
    """Step 1 (free). Returns (email, source, reason), or (None, None, reason)."""
    if row.get("email") and row.get("email_status") == "not_checked":
        return row["email"], row.get("email_source") or "website", "address already on file"
    f, fl, l = full_name(row)
    if not l:
        return None, "skip", "first name only — skipped"
    found = domain_emails(row)
    mine = own_address(found, row)
    if mine:
        return mine, "website", "their own address is on the website"
    if hint_patterns:
        p, why = hint_patterns[0], "format learned from staff email"
    else:
        p, why = pattern_from(found, row)
    if p and PATTERNS[p](f, l):
        return f"{PATTERNS[p](f, l)}@{row['domain']}", "site_pattern", why
    return None, None, "nothing on the website"


def personal(email, row):
    return classify_email(email, row["domain"], row["business_name"]) == "personal"


class Context:
    """Shared state for one run: tools, credits, verifiers."""

    def __init__(self, budget, dry=False):
        self.credits = Credits()
        self.finders = [] if dry else finder_order()
        self.pool = None                 # set in main() once finder credits are known
        self.budget = budget
        self.reoon = None
        self.reoon_left = 0
        self.reoon_out = False
        self.reminders = []
        self.tool_locks = {t.name: threading.Lock() for t in self.finders}
        self.last_call = {}
        self.notes = []
        self.domains = load_domain_status()
        self.free_verified = 0          # leads verified by a finder tool's own check (no credit)
        self.catch_all_saved = 0        # credits not spent because the domain was known catch-all

    def mark_catch_all(self, domain, source):
        with lock:
            self.domains.setdefault(domain, {"status": "catch_all", "source": source,
                                             "date": date.today().isoformat()})

    def known_catch_all(self, domain):
        return self.domains.get(domain, {}).get("status") == "catch_all"

    def refresh_remaining(self):
        for t in self.finders:
            try:
                n = t.remaining()
                if n is not None:
                    self.credits.report_remaining(t.name, n)
            except ToolUnavailable as e:
                self.notes.append(str(e))
                self.credits.exhaust(t.name, for_month="credits" in str(e))
            except Exception:
                pass

    def call_tool(self, tool, row, f, l):
        import time
        with self.tool_locks[tool.name]:
            gap = TOOL_GAP.get(tool.name, 0.5) - (time.time() - self.last_call.get(tool.name, 0))
            if gap > 0:
                time.sleep(gap)
            key = f"{f}|{l}|{row['domain']}"
            res, was_cached = cached(tool.name, key, lambda: tool.find(f, l, row["domain"]))
            self.last_call[tool.name] = time.time()
        if not was_cached:
            cost = res.get("credits", 1 if res.get("email") else 0)
            if tool.name == "lusha" and not res.get("email"):
                cost = res.get("credits", 0)
            if cost:
                with lock:
                    self.credits.spend(tool.name, cost)
        return res


def load_domain_status():
    """{domain: {"status": "catch_all", ...}}. Seeded once from past Reoon answers."""
    if DOMAIN_STATUS.exists():
        return json.loads(DOMAIN_STATUS.read_text())
    out = {}
    if CHECK_LOG.exists():
        for x in csv.DictReader(open(CHECK_LOG)):
            st = x["reoon_status"].split(":")[-1]
            if st in ("catch_all", "accept_all") and "@" in x["email_tried"]:
                out.setdefault(x["email_tried"].split("@")[1].lower(),
                               {"status": "catch_all", "source": "earlier check",
                                "date": x["date"]})
    return out


def save_domain_status(domains):
    DOMAIN_STATUS.parent.mkdir(parents=True, exist_ok=True)
    tmp = DOMAIN_STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(domains, indent=1, sort_keys=True))
    tmp.replace(DOMAIN_STATUS)


def finder_trusted(res):
    """True when the finder tool itself checked this address as valid recently."""
    if res.get("status") != "valid" or not res.get("verified_on"):
        return False
    try:
        age = (date.today() - date.fromisoformat(res["verified_on"])).days
    except ValueError:
        return False
    return 0 <= age <= FINDER_TRUST_DAYS


def finder_step(row, ctx, f, l, log):
    """Step 2: free finder tools. Returns (email, source, reason, catch_all, trusted)."""
    for tool in ctx.finders:
        with lock:
            left = ctx.credits.left(tool.name)
        if left <= 0:
            continue
        try:
            res = ctx.call_tool(tool, row, f, l)
        except ToolUnavailable as e:
            with lock:
                ctx.credits.exhaust(tool.name, for_month="credits" in str(e) or "refused" in str(e))
                ctx.notes.append(str(e))
            continue
        except (requests.RequestException, ValueError):
            continue
        log.append({"date": date.today().isoformat(), "place_id": row["place_id"],
                    "business_name": row["business_name"],
                    "email_tried": res.get("email") or "", "reoon_status": f"{tool.name}:"
                    + (res.get("status") or ("found" if res.get("email") else "none")),
                    "score": "", "cached": ""})
        email = (res.get("email") or "").lower()
        if res.get("catch_all"):
            return email or None, tool.name, f"{tool.name}: domain is catch-all", True, False
        if email and email.endswith("@" + row["domain"]) and personal(email, row):
            return email, tool.name, f"found by {tool.name}", False, finder_trusted(res)
    return None, None, "no tool found it", False, False


# ---------- free DNS check ----------

def has_mail_server(domain):
    MX_CACHE.mkdir(parents=True, exist_ok=True)
    f = MX_CACHE / f"{domain}.json"
    if f.exists():
        return json.loads(f.read_text())["mx"]
    try:
        mx = [str(a.exchange) for a in dns.resolver.resolve(domain, "MX", lifetime=10)]
    except dns.resolver.NXDOMAIN:
        mx = []
    except Exception:
        return True   # DNS hiccup: don't skip, let Reoon decide
    f.write_text(json.dumps({"mx": mx}))
    return bool(mx)


# ---------- Reoon ----------

class Reoon:
    def __init__(self, key, budget):
        self.key, self.budget = key, budget
        self.session = requests.Session()

    def balance(self):
        r = self.session.get(BALANCE_URL, params={"key": self.key}, timeout=30)
        return r.json()

    @staticmethod
    def cached(email):
        """Saved answer for this address, or None. Free."""
        path = CACHE / (hashlib.sha256(email.encode()).hexdigest()[:24] + ".json")
        return json.loads(path.read_text()) if path.exists() else None

    def verify(self, email):
        """Returns (result_dict, was_cached)."""
        path = CACHE / (hashlib.sha256(email.encode()).hexdigest()[:24] + ".json")
        if path.exists():
            return json.loads(path.read_text()), True
        with lock:
            self.budget.spend()                 # raises BudgetReached at the cap
        try:
            r = self.session.get(VERIFY_URL, timeout=120,
                                 params={"email": email, "key": self.key, "mode": "power"})
        except requests.RequestException as e:
            return {"status": "unknown", "error": type(e).__name__}, False
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code != 200 or data.get("status") not in KNOWN_STATUSES:
            msg = str(data.get("reason") or data.get("message") or data.get("detail") or "")[:200]
            raise RuntimeError(f"Reoon error {r.status_code}: {msg or 'no details'}")
        if data.get("status") != "unknown":       # unknown is refunded → may retry later
            CACHE.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data))
        return data, False


def is_usable(d):
    """Owner's rule: only a clean 'safe' result counts."""
    return (d.get("status") == "safe" and d.get("is_safe_to_send", True) is not False
            and not d.get("is_role_account") and not d.get("is_disposable")
            and not d.get("is_catch_all") and not d.get("is_spamtrap"))



class OutOfVerifyCredits(Exception):
    pass


def verify_one(email, ctx):
    """ONE verification: Reoon first, then the free-verifier pool. Returns (dict, cached, by)."""
    if ctx.reoon:
        hit = ctx.reoon.cached(email)
        if hit is not None:
            return hit, True, "reoon"
        # Reserve a credit BEFORE calling, so parallel checks can never overspend
        # (this is what made "Credits left" go below zero).
        with lock:
            reserved = ctx.reoon_left > 0
            if reserved:
                ctx.reoon_left -= 1
    else:
        reserved = False
    if reserved:
        try:
            d, was_cached = ctx.reoon.verify(email)
            if was_cached or d.get("status") == "unknown":   # not charged → give it back
                with lock:
                    if not ctx.reoon_out:
                        ctx.reoon_left += 1
            return d, was_cached, "reoon"
        except RuntimeError as e:          # e.g. out of credits
            with lock:
                ctx.reoon_left = 0
                ctx.reoon_out = True
                ctx.notes.append(str(e))
    vpath = VERIFY_CACHE / (hashlib.sha256(email.encode()).hexdigest()[:24] + ".json")
    if vpath.exists():
        saved = json.loads(vpath.read_text())
        return saved["result"], True, saved["by"]
    if ctx.pool:
        with lock:
            ctx.budget.spend()                 # same per-run cap as Reoon
        try:
            d, by = ctx.pool.verify(email, lock)
        except ToolUnavailable:
            with lock:
                ctx.budget.used -= 1           # nothing was charged
            raise OutOfVerifyCredits("all free API verifiers are used up for now")
        if d.get("status") != "unknown":
            VERIFY_CACHE.mkdir(parents=True, exist_ok=True)
            vpath.write_text(json.dumps({"result": d, "by": by}))
        return d, False, by
    raise OutOfVerifyCredits("all free API verifiers are used up for now")


def work_on(row, ctx, hint_patterns):
    """Returns (outcome, log rows). Never touches the CSV itself."""
    log, today = [], date.today().isoformat()
    mail_domain = email_domain(row)
    if not has_mail_server(mail_domain):
        return {"status": "not_found", "note": "no mail server", "found_by": "-"}, log
    email, source, why = site_candidate(row, hint_patterns.get(row["domain"], []))
    if source == "skip":
        return {"status": "not_found", "note": why, "skip": True}, log
    f, fl, l = full_name(row)
    # A domain already known to accept any address: no tool call, no credit.
    if ctx.known_catch_all(mail_domain) or ctx.known_catch_all(row["domain"]):
        with lock:
            ctx.catch_all_saved += 1
        return {"status": "catch_all", "email": email or f"{f}@{mail_domain}",
                "source": source or "pattern_guess", "found_by": source or "pattern_guess",
                "note": "domain already known catch-all (no credit spent)"}, log
    trusted = False
    if not email:
        email, source, why, catch_all, trusted = finder_step(row, ctx, f, l, log)
        if catch_all:
            ctx.mark_catch_all(row["domain"], source)
            return {"status": "catch_all", "email": email or f"{f}@{mail_domain}",
                    "source": source, "note": why, "found_by": source}, log
    if trusted:            # the finder tool checked it itself within 30 days
        with lock:
            ctx.free_verified += 1
        log.append({"date": today, "place_id": row["place_id"], "business_name": row["business_name"],
                    "email_tried": email, "reoon_status": f"{source}:valid", "score": "",
                    "cached": "free"})
        return {"email": email, "source": source, "found_by": source, "verified_by": source,
                "status": "valid", "note": f"{why}, checked valid by {source} (no credit)"}, log
    if not email:
        email, source, why = f"{f}@{mail_domain}", "pattern_guess", (
            "best guess first@" if mail_domain == row["domain"]
            else f"best guess first@ on the clinic's email domain {mail_domain}")
    try:
        d, was_cached, by = verify_one(email, ctx)
    except OutOfVerifyCredits:
        return {"status": "awaiting_manual", "email": email, "source": source,
                "found_by": source, "note": f"{why} — saved for the manual CSV check"}, log
    st = d.get("status", "unknown")
    log.append({"date": today, "place_id": row["place_id"], "business_name": row["business_name"],
                "email_tried": email, "reoon_status": st if by == "reoon" else f"{by}:{st}",
                "score": d.get("overall_score", ""), "cached": "yes" if was_cached else "no"})
    base = {"email": email, "source": source, "found_by": source, "verified_by": by}
    if is_usable(d):
        return {**base, "status": "valid", "note": why}, log
    if st == "catch_all" or d.get("is_catch_all"):
        ctx.mark_catch_all(email.split("@")[1], by)
        return {**base, "status": "catch_all", "note": "domain accepts any address"}, log
    if st == "unknown":
        return {"status": "unknown", "note": "mail server would not confirm",
                "found_by": source, "verified_by": by}, log
    if st == "inbox_full":
        return {**base, "status": "risky", "note": "inbox full"}, log
    return {"status": "not_found", "note": f"{email.split('@')[0]}@ is {st} ({why})",
            "found_by": source, "verified_by": by}, log

# ---------- files ----------

def read_rows():
    with open(DATA_FILE, newline="") as f:
        return list(csv.DictReader(f))


def write_rows(rows):
    with open(PROJECT_DIR / "config" / "schema.csv", newline="") as f:
        columns = [r["column"] for r in csv.DictReader(f)]
    tmp = DATA_FILE.with_suffix(".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(DATA_FILE)


def append_log(entries):
    if not entries:
        return
    new = not CHECK_LOG.exists()
    with open(CHECK_LOG, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(entries[0]))
        if new:
            w.writeheader()
        w.writerows(entries)


def apply(row, outcome):
    """Fill only blank / script-set email cells."""
    if outcome.get("skip"):
        return
    if row.get("email_source", "") not in SCRIPT_SOURCES:
        return
    if row.get("email_status", "") not in OPEN_STATUSES or row.get("email_checked_on"):
        return
    if outcome["status"] == "awaiting_manual":
        # Keep the best guess; it is checked by the nightly manual CSV upload (or by
        # an API verifier on the next run). email_checked_on stays blank.
        row["email"], row["email_source"] = outcome["email"], outcome["source"]
        row["email_status"] = "not_checked"
        return
    row["email_status"] = outcome["status"]
    row["email_verified_by"] = outcome.get("verified_by", "")
    row["send_list"] = {"valid": "verified", "catch_all": "catch_all"}.get(outcome["status"], "")
    row["email_checked_on"] = date.today().isoformat()
    if outcome.get("email"):
        row["email"], row["email_source"] = outcome["email"], outcome["source"]
    elif row.get("email_source") == "website":   # website email turned out bad
        row["email"] = ""
    row["ready_to_send"] = "YES" if outcome["status"] == "valid" else "NO"


# ---------- main ----------

def review_counts():
    counts = {}
    if RAW_FILE.exists():
        for r in csv.DictReader(open(RAW_FILE)):
            try:
                counts[r["place_id"]] = max(counts.get(r["place_id"], 0), int(r["review_count"] or 0))
            except ValueError:
                pass
    return counts


REVIEWS = review_counts()


def priority(r):
    """Independent clinics → founder/owner/CEO → full name → most Google reviews."""
    independent = 0 if not r.get("ownership_type") else 1
    senior = 0 if r.get("contact_role") in ("owner_founder", "ceo") else 1
    full_name = 0 if r.get("contact_last_name") else 1
    return (independent, senior, full_name, -REVIEWS.get(r["place_id"], 0))



def is_chain_or_franchise(r):
    """Chain (4+ listings / known brand) or the clinic's own site mentions franchising."""
    if r.get("ownership_type") == "chain":
        return True
    f = CRAWL_DIR / f"{r['place_id']}.json"
    if not f.exists():
        return False
    try:
        return "franchis" in json.dumps(json.loads(f.read_text()).get("snippets", [])).lower()
    except ValueError:
        return False


def main():
    ap = argparse.ArgumentParser(description="Free-first email waterfall + ONE verification.")
    ap.add_argument("--limit", type=int, help="work on at most this many clinics")
    ap.add_argument("--names", help="comma-separated parts of clinic names")
    ap.add_argument("--recheck", action="store_true",
                    help="also retry clinics marked not_found / unknown earlier")
    ap.add_argument("--dry-run", action="store_true", help="show the plan; use nothing")
    args = ap.parse_args()

    rows = read_rows()
    def eligible(r):
        if not (r.get("contact_first_name") and r.get("domain")):
            return False
        if is_chain_or_franchise(r):      # owner: skip chains/franchises before any credit
            return False
        if r.get("email_source", "") not in SCRIPT_SOURCES:
            return False
        if not r.get("email_checked_on"):
            return r.get("email_status", "") in OPEN_STATUSES
        return args.recheck and r.get("email_status") in ("not_found", "unknown")
    todo = [r for r in rows if eligible(r)]
    if args.names:
        parts = [p.strip().lower() for p in args.names.split(",") if p.strip()]
        todo = [r for r in todo if any(p in r["business_name"].lower() for p in parts)]
    todo.sort(key=priority)
    if args.limit:
        todo = todo[:args.limit]
    hints = load_hint_patterns(rows)

    if args.dry_run:
        ctx_tools = [t.name for t in finder_order()] or ["(no finder keys in .env yet)"]
        print(f"\nDRY RUN — nothing used. Finder tools with keys: {', '.join(ctx_tools)}\n")
        n_site = n_skip = n_mx = n_ca = 0
        known = load_domain_status()
        for r in todo:
            if not has_mail_server(email_domain(r)):
                n_mx += 1
                print(f"  {r['business_name'][:38]:38} → skip: no mail server")
                continue
            if known.get(email_domain(r), {}).get("status") == "catch_all" or \
                    known.get(r["domain"], {}).get("status") == "catch_all":
                n_ca += 1
                print(f"  {r['business_name'][:38]:38} → catch-all already known (free)")
                continue
            email, source, why = site_candidate(r, hints.get(r["domain"], []))
            if source == "skip":
                n_skip += 1
                print(f"  {r['business_name'][:38]:38} → skip: {why}")
            elif email:
                n_site += 1
                print(f"  {r['business_name'][:38]:38} → {email}  [website, free: {why}]")
            else:
                f, _, _ = full_name(r)
                print(f"  {r['business_name'][:38]:38} → finder tools, else {f}@{email_domain(r)}")
        print(f"\n{len(todo)} clinics: {n_site} have a free website-based address, "
              f"{len(todo) - n_site - n_skip - n_mx - n_ca} go to the finder tools, "
              f"{n_skip} skipped (no full name), {n_mx} skipped (no mail server), "
              f"{n_ca} catch-all already known (free).\n"
              f"Verification: at most ONE check per person → at most "
              f"{len(todo) - n_skip - n_mx - n_ca} checks.\n")
        return

    if args.recheck:
        for r in todo:
            if r.get("email_checked_on"):
                r["email_checked_on"] = ""
                if r.get("email_status") == "unknown":
                    r["email_status"] = ""

    budget = CallBudget("email_verify", "MAX_VERIFY_CALLS_PER_RUN", 500, USD_PER_CHECK)
    ctx = Context(budget)
    key = (os.getenv("REOON_API_KEY") or "").strip()
    if key:
        ctx.reoon = Reoon(key, budget)
        try:
            bal = ctx.reoon.balance()
            daily = int(bal.get("remaining_daily_credits") or 0)
            ctx.reoon_left = daily + int(bal.get("remaining_instant_credits") or 0)
            if daily == 0:
                ctx.reminders.append(
                    "Reoon shows 0 free daily credits today. Reoon only gives the 20 daily "
                    "credits on days you log in — log in at emailverifier.reoon.com, then "
                    "ask Claude to re-run the email waterfall. (If you already logged in, "
                    "today's 20 were used up earlier.)")
        except Exception:
            ctx.reoon_left = budget.max_calls
    ctx.refresh_remaining()
    ctx.pool = VerifierPool(ctx.credits)
    tools = ", ".join(f"{t.name} ({ctx.credits.left(t.name)} left)" for t in ctx.finders) \
        or "none (no finder keys in .env yet)"
    others = ", ".join(f"{k}: {v}" for k, v in ctx.pool.total_left().items()) or \
        "none yet (no keys in .env)"
    print(f"\nVerifier credits — Reoon: {ctx.reoon_left}; others: {others}")
    print(f"Finder tools: {tools}")
    print(f"Working on {len(todo)} clinics...\n")

    by_id = {r["place_id"]: r for r in rows}
    counts, found_by, run_log, stopped = Counter(), Counter(), [], None
    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        futures = {pool.submit(work_on, r, ctx, hints): r for r in todo}
        for fut in as_completed(futures):
            r = futures[fut]
            try:
                outcome, log = fut.result()
            except (BudgetReached, OutOfVerifyCredits, RuntimeError) as e:
                stopped = str(e)
                continue
            if outcome.get("skip"):
                counts["skipped (no full name)"] += 1
                continue
            with lock:
                append_log(log)
                run_log.extend(log)
                apply(by_id[r["place_id"]], outcome)
                counts[outcome["status"]] += 1
                if outcome.get("email") and outcome.get("found_by"):
                    found_by[outcome["found_by"]] += 1
            print(f"  {r['business_name'][:38]:38} {outcome['status']:<10} "
                  f"{outcome.get('email', ''):<38} {outcome.get('note', '')}")
    write_rows(rows)
    budget.write_log()
    ctx.credits.save()
    save_domain_status(ctx.domains)
    ctx.pool.credits.save()

    def charged(x):        # Reoon refunds "unknown"; other tools are counted as charged
        return x["cached"] == "no" and not (":" not in x["reoon_status"]
                                            and x["reoon_status"] == "unknown")
    by_tool = Counter((x["reoon_status"].split(":")[0] if ":" in x["reoon_status"] else "reoon")
                      for x in run_log if charged(x))
    verify_charged = sum(by_tool.values())
    new_valid = counts.get("valid", 0)
    checked = sum(v for k, v in counts.items()
                  if not k.startswith("skipped") and k != "awaiting_manual")
    print("\n— Run report —")
    print(f"Leads checked: {checked}   ({dict(counts)})")
    print(f"Emails found per source: {dict(found_by) or 'none'}")
    used = dict(ctx.credits.run_used)
    for tool, n in by_tool.items():
        used[f"verify:{tool}"] = n
    print(f"Credits used per tool this run: {used}")
    left = {t.name: ctx.credits.left(t.name) for t in ctx.finders}
    reoon_left = ctx.reoon_left
    if ctx.reoon:
        try:                                    # ask Reoon for the real number (free)
            bal = ctx.reoon.balance()
            reoon_left = int(bal.get("remaining_daily_credits") or 0) + \
                int(bal.get("remaining_instant_credits") or 0)
        except Exception:
            pass
    left["reoon"] = max(0, reoon_left)
    left.update({k: max(0, v) for k, v in ctx.pool.total_left().items()})
    print(f"Credits left: {left}")
    print(f"Send-ready leads added: {new_valid}   "
          f"(total ready to send: {sum(r.get('ready_to_send') == 'YES' for r in rows)})")
    if counts.get("awaiting_manual"):
        print(f"Saved for tonight's manual CSV check: {counts['awaiting_manual']} "
              f"(python scripts/manual_verify.py export)")
    if new_valid:
        print(f"Verification credits per verified lead this run: {verify_charged / new_valid:.1f}")
    if CHECK_LOG.exists():
        all_log = list(csv.DictReader(open(CHECK_LOG)))
        total = sum(1 for x in all_log if x["cached"] == "no"
                    and not x["reoon_status"].endswith("unknown"))
        total_valid = sum(r.get("ready_to_send") == "YES" for r in rows)
        if total_valid:
            print(f"All runs so far: {total} verification credits → {total_valid} verified "
                  f"leads = {total / total_valid:.1f} per lead")
    if ctx.free_verified:
        print(f"Verified free by a finder tool's own recent check: {ctx.free_verified}")
    if ctx.catch_all_saved:
        print(f"Credits saved on domains already known catch-all: {ctx.catch_all_saved}")
    for n in dict.fromkeys(ctx.notes + ctx.pool.notes):
        print(f"Note: {n}")
    for n in ctx.reminders:
        print(f"Reminder: {n}")
    if stopped:
        print(f"\nStopped early: {stopped}  (progress saved; next run continues)")
    print()


if __name__ == "__main__":
    main()
