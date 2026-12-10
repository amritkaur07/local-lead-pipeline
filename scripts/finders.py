"""
Free-tier email finder tools + monthly credit tracking, used by scripts/find_emails.py.

Order and monthly free limits come from config/free_tiers.csv. A tool is used only if
its key is in .env AND it still has free credits this month. Every answer (found or not)
is cached in cache/finders/<tool>/ so the same lookup is never repeated. Credits used are
kept in data/credits.json (resets each calendar month).

Never stored: phone numbers (Lusha is asked to reveal emails only).
"""

import csv
import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path

import requests

PROJECT_DIR = Path(__file__).resolve().parent.parent
TIERS_FILE = PROJECT_DIR / "config" / "free_tiers.csv"
CREDITS_FILE = PROJECT_DIR / "data" / "credits.json"
CACHE = PROJECT_DIR / "cache" / "finders"


class ToolUnavailable(Exception):
    """Out of credits, key refused, rate-limited… → move on to the next tool."""


# ---------- monthly credits file ----------

def load_tiers():
    with open(TIERS_FILE, newline="") as f:
        return list(csv.DictReader(f))


class Credits:
    def __init__(self):
        month = date.today().strftime("%Y-%m")
        data = json.loads(CREDITS_FILE.read_text()) if CREDITS_FILE.exists() else {}
        if data.get("month") != month:
            data = {"month": month, "used": {}, "remaining_reported": {}, "exhausted": {}}
        self.data = data
        self.tiers = {t["tool"]: t for t in load_tiers()}
        self.run_used = {}

    def limit(self, tool):
        return int(self.tiers.get(tool, {}).get("monthly_free") or 0)

    def left(self, tool):
        if self.data["exhausted"].get(tool) in (date.today().isoformat(), "month"):
            return 0
        reported = self.data["remaining_reported"].get(tool)
        local = self.limit(tool) - self.data["used"].get(tool, 0)
        return min(local, reported) if reported is not None else local

    def spend(self, tool, n=1):
        self.data["used"][tool] = self.data["used"].get(tool, 0) + n
        self.run_used[tool] = self.run_used.get(tool, 0) + n
        if self.data["remaining_reported"].get(tool) is not None:
            self.data["remaining_reported"][tool] -= n

    def report_remaining(self, tool, n):
        self.data["remaining_reported"][tool] = int(n)

    def exhaust(self, tool, for_month=False):
        self.data["exhausted"][tool] = "month" if for_month else date.today().isoformat()

    def save(self):
        CREDITS_FILE.parent.mkdir(exist_ok=True)
        CREDITS_FILE.write_text(json.dumps(self.data, indent=1))


# ---------- cache ----------

def cached(tool, key, fn):
    path = CACHE / tool / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json")
    if path.exists():
        return json.loads(path.read_text()), True
    result = fn()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result))
    return result, False


def _check(r, tool):
    if r.status_code in (401, 403):
        raise ToolUnavailable(f"{tool}: key refused ({r.status_code})")
    if r.status_code == 402:
        raise ToolUnavailable(f"{tool}: out of credits")
    if r.status_code == 429:
        raise ToolUnavailable(f"{tool}: rate limit reached")


# ---------- tools ----------
# Each find() returns {"email": str|None, "catch_all": bool, "status": str} and costs
# credits only when an email comes back (each vendor's documented rule).

class Hunter:
    name = "hunter"

    def __init__(self):
        self.key = os.getenv("HUNTER_API_KEY", "").strip()

    def remaining(self):
        r = requests.get("https://api.hunter.io/v2/account", params={"api_key": self.key},
                         timeout=30)
        _check(r, self.name)
        req = r.json().get("data", {}).get("requests", {})
        pool = req.get("credits") or req.get("searches") or {}
        return pool.get("remaining")

    def find(self, first, last, domain):
        r = requests.get("https://api.hunter.io/v2/email-finder", timeout=40, params={
            "domain": domain, "first_name": first, "last_name": last, "api_key": self.key})
        _check(r, self.name)
        d = (r.json() or {}).get("data") or {}
        ver = d.get("verification") or {}
        status = ver.get("status") or ""
        return {"email": d.get("email"), "status": status,
                "verified_on": str(ver.get("date") or "")[:10],   # when the tool last checked it
                "catch_all": bool(d.get("accept_all")) or status == "accept_all"}


class Tomba:
    name = "tomba"

    def __init__(self):
        self.headers = {"X-Tomba-Key": os.getenv("TOMBA_API_KEY", "").strip(),
                        "X-Tomba-Secret": os.getenv("TOMBA_API_SECRET", "").strip()}

    def remaining(self):
        r = requests.get("https://api.tomba.io/v1/me", headers=self.headers, timeout=30)
        _check(r, self.name)
        p = (r.json().get("data") or r.json()).get("pricing", {})
        return p.get("available_searches")

    def find(self, first, last, domain):
        r = requests.get("https://api.tomba.io/v1/email-finder", headers=self.headers,
                         timeout=40, params={"domain": domain, "first_name": first,
                                             "last_name": last})
        _check(r, self.name)
        if r.status_code == 400:
            return {"email": None, "status": "unknown_record", "catch_all": False}
        d = (r.json() or {}).get("data") or {}
        ver = d.get("verification") or {}
        status = ver.get("status") or ""
        return {"email": d.get("email"), "status": status,
                "verified_on": str(ver.get("date") or "")[:10],   # when the tool last checked it
                "catch_all": bool(d.get("accept_all")) or status == "accept_all"}


class Prospeo:
    name = "prospeo"

    def __init__(self):
        self.headers = {"X-KEY": os.getenv("PROSPEO_API_KEY", "").strip(),
                        "Content-Type": "application/json"}

    def remaining(self):
        r = requests.get("https://api.prospeo.io/account-information", headers=self.headers,
                         timeout=30)
        _check(r, self.name)
        return (r.json().get("response") or {}).get("remaining_credits")

    def find(self, first, last, domain):
        r = requests.post("https://api.prospeo.io/enrich-person", headers=self.headers,
                          timeout=40, json={"only_verified_email": True, "data": {
                              "first_name": first, "last_name": last,
                              "company_website": domain}})
        _check(r, self.name)
        body = r.json() or {}
        if body.get("error"):
            code = body.get("error_code", "")
            if code == "NO_MATCH":
                return {"email": None, "status": "no_match", "catch_all": False}
            if code in ("INSUFFICIENT_CREDITS", "INVALID_API_KEY"):
                raise ToolUnavailable(f"prospeo: {code}")
            raise ToolUnavailable(f"prospeo: {code or 'error'}")
        e = ((body.get("person") or {}).get("email") or {})
        return {"email": e.get("email"), "status": e.get("status", ""), "catch_all": False}


class Lusha:
    name = "lusha"

    def __init__(self):
        self.headers = {"api_key": os.getenv("LUSHA_API_KEY", "").strip(),
                        "Content-Type": "application/json"}

    def remaining(self):
        r = requests.get("https://api.lusha.com/v3/account/usage", headers=self.headers,
                         timeout=30)
        _check(r, self.name)
        return (r.json().get("credits") or {}).get("remaining")

    def find(self, first, last, domain):
        r = requests.post("https://api.lusha.com/v3/contacts/search", headers=self.headers,
                          timeout=40, json={"contacts": [{
                              "clientReferenceId": "1", "firstName": first,
                              "lastName": last, "companyDomain": domain}]})
        _check(r, self.name)
        res = (r.json().get("results") or [{}])[0]
        if res.get("error") or not res.get("id"):
            return {"email": None, "status": "not_found", "catch_all": False}
        r2 = requests.post("https://api.lusha.com/v3/contacts/enrich", headers=self.headers,
                           timeout=40, json={"ids": [res["id"]], "reveal": ["emails"]})
        _check(r2, self.name)
        res2 = (r2.json().get("results") or [{}])[0]
        emails = [e for e in res2.get("emails", []) if e.get("type") == "work"] \
            or res2.get("emails", [])
        return {"email": emails[0]["email"] if emails else None,
                "status": emails[0].get("confidence", "") if emails else "not_found",
                "catch_all": False, "credits": 2 if emails else 1}


TOOLS = {"hunter": Hunter, "tomba": Tomba, "prospeo": Prospeo, "lusha": Lusha}


def finder_order():
    """API finder tools in the owner's order, only those with keys in .env."""
    out = []
    for t in load_tiers():
        if t["kind"] == "finder" and t["how_to_use"] == "api" and t["tool"] in TOOLS:
            keys = [k for k in t["env_keys"].split(";") if k]
            if keys and all(os.getenv(k, "").strip() for k in keys):
                out.append(TOOLS[t["tool"]]())
    return out


# ---------- ZeroBounce (backup verifier) ----------

ZB_STATUSES = {"valid", "invalid", "catch-all", "unknown", "spamtrap", "abuse", "do_not_mail"}


class ZeroBounce:
    name = "zerobounce"

    def __init__(self):
        self.key = os.getenv("ZEROBOUNCE_API_KEY", "").strip()

    def enabled(self):
        return bool(self.key)

    def remaining(self):
        r = requests.get("https://api.zerobounce.net/v2/getcredits",
                         params={"api_key": self.key}, timeout=30)
        try:
            return int(float(r.json().get("Credits", 0)))
        except (ValueError, TypeError):
            return None

    def verify(self, email):
        """Returns a Reoon-style dict so find_emails can treat both verifiers alike."""
        r = requests.get("https://api.zerobounce.net/v2/validate", timeout=60,
                         params={"api_key": self.key, "email": email, "ip_address": ""})
        d = r.json() if r.content else {}
        st = (d.get("status") or "").lower()
        if r.status_code != 200 or st not in ZB_STATUSES:
            raise ToolUnavailable(f"zerobounce: unexpected reply ({r.status_code})")
        mapped = {"valid": "safe", "catch-all": "catch_all", "unknown": "unknown",
                  "invalid": "invalid", "spamtrap": "spamtrap", "abuse": "invalid",
                  "do_not_mail": "role_account"}[st]
        return {"email": email, "status": mapped, "zerobounce_status": st,
                "zerobounce_sub_status": d.get("sub_status", ""),
                "is_catch_all": st == "catch-all"}
