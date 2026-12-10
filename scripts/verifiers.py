"""
Free email verifiers used after Reoon, in the order of config/verifiers.csv
(daily-reset tools first, then monthly, then one-time sign-up credits).

Each verify() returns a Reoon-style dict so find_emails.py treats every tool alike:
    {"status": "safe" | "invalid" | "catch_all" | "unknown" | "role_account" | "disposable",
     "is_catch_all": bool, "<tool>_raw": what the tool said}
Strict on purpose: any reply we don't recognise raises ToolUnavailable — that tool is
skipped for the rest of the run, the answer is NOT cached and NEVER counted as valid.

Credits per tool are tracked in data/verifier_credits.json; a tool's count resets when
its period changes (each day / each month); one-time credits never reset.
Facts about each tool's free plan were checked on its own website on 2026-11-18
(see the source_checked column of config/verifiers.csv; re-checked 2026-11-19).
Monthly credits are paced: each day may use at most its share (free ÷ days in month).
"""

import csv
import json
import os
import time
from datetime import date
from pathlib import Path

import requests

from finders import ToolUnavailable

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILE = PROJECT_DIR / "config" / "verifiers.csv"
CREDITS_FILE = PROJECT_DIR / "data" / "verifier_credits.json"


def load_config():
    with open(CONFIG_FILE, newline="") as f:
        return sorted(csv.DictReader(f), key=lambda t: int(t["order"]))


def period_key(reset):
    today = date.today()
    return {"daily": today.isoformat(), "monthly": today.strftime("%Y-%m")}.get(reset, "once")


class VerifierCredits:
    def __init__(self):
        self.cfg = {t["tool"]: t for t in load_config()}
        self.data = json.loads(CREDITS_FILE.read_text()) if CREDITS_FILE.exists() else {}
        for tool, t in self.cfg.items():
            p = period_key(t["reset"])
            if self.data.get(tool, {}).get("period") != p:
                self.data[tool] = {"period": p, "used": 0, "exhausted": False}
        self.run_used = {}

    def left(self, tool):
        d = self.data.get(tool)
        if not d or d["exhausted"]:
            return 0
        free = int(self.cfg[tool]["free"])
        room = free - d["used"]
        if self.cfg[tool]["reset"] == "monthly" and self.cfg[tool]["how"] == "api":
            # steady daily share of the monthly credits (e.g. 1,000/month → 33/day);
            # manual upload tools get their whole monthly amount (no tiny daily files)
            import calendar
            today = date.today()
            daily_cap = -(-free // calendar.monthrange(today.year, today.month)[1])
            if d.get("day") != today.isoformat():
                d["day"], d["day_used"] = today.isoformat(), 0
            room = min(room, daily_cap - d["day_used"])
        return max(0, room)

    def spend(self, tool, n=1):
        self.data[tool]["used"] += n
        if self.cfg[tool]["reset"] == "monthly" and self.cfg[tool]["how"] == "api":
            today = date.today().isoformat()
            if self.data[tool].get("day") != today:
                self.data[tool]["day"], self.data[tool]["day_used"] = today, 0
            self.data[tool]["day_used"] += n
        self.run_used[tool] = self.run_used.get(tool, 0) + n

    def exhaust(self, tool):
        self.data[tool]["exhausted"] = True

    def save(self):
        CREDITS_FILE.parent.mkdir(exist_ok=True)
        CREDITS_FILE.write_text(json.dumps(self.data, indent=1))


def _result(tool, status, raw, catch_all=None):
    return {"status": status, "is_catch_all": status == "catch_all" if catch_all is None
            else catch_all, f"{tool}_raw": raw}


def _json(r, tool):
    if r.status_code in (401, 403):
        raise ToolUnavailable(f"{tool}: key refused ({r.status_code})")
    if r.status_code in (402,):
        raise ToolUnavailable(f"{tool}: out of credits")
    if r.status_code == 429:
        raise ToolUnavailable(f"{tool}: rate limit reached")
    if r.status_code != 200:
        raise ToolUnavailable(f"{tool}: unexpected reply ({r.status_code})")
    try:
        return r.json()
    except ValueError:
        raise ToolUnavailable(f"{tool}: reply was not JSON")


# ---------- the tools ----------

class Verifalia:
    """POST /v2.7/email-validations, HTTP Basic auth (verifalia.com/developers)."""
    name, gap = "verifalia", 0.2

    def __init__(self):
        self.auth = (os.getenv("VERIFALIA_USERNAME", "").strip(),
                     os.getenv("VERIFALIA_PASSWORD", "").strip())

    def verify(self, email):
        r = requests.post("https://api.verifalia.com/v2.7/email-validations",
                          params={"waitTime": 30000}, auth=self.auth, timeout=60,
                          json={"entries": [{"inputData": email}]})
        if r.status_code == 202:
            raise ToolUnavailable("verifalia: still working on it (try again later)")
        d = _json(r, self.name)
        try:
            e = d["entries"]["data"][0]
            cls, st = e["classification"], e.get("status", "")
        except (KeyError, IndexError, TypeError):
            raise ToolUnavailable("verifalia: unexpected reply format")
        raw = f"{cls}/{st}"
        if "CatchAll" in st:
            return _result(self.name, "catch_all", raw)
        if cls == "Deliverable" and st == "Success":
            return _result(self.name, "safe", raw)
        if cls == "Undeliverable":
            return _result(self.name, "invalid", raw)
        if cls in ("Risky", "Unknown", "Deliverable"):
            return _result(self.name, "unknown", raw)
        raise ToolUnavailable(f"verifalia: unknown classification {cls!r}")


class MyEmailVerifier:
    """GET client.myemailverifier.com/verifier/validate_single/<email>/<key> (tested 2026-11-22;
    the older /verifysingle/ path returns the login page)."""
    name, gap = "myemailverifier", 2.0          # site: 30 single checks per minute

    def __init__(self):
        self.key = os.getenv("MYEMAILVERIFIER_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get(f"https://client.myemailverifier.com/verifier/validate_single/{email}/{self.key}",
                         timeout=60)
        d = _json(r, self.name)
        st = str(d.get("Status") or "").strip().lower().replace(" ", "-")
        if not st:
            raise ToolUnavailable("myemailverifier: reply had no Status")
        def yes(v):
            return str(v).strip().lower() in ("true", "1")
        if yes(d.get("Disposable_Domain")):
            return _result(self.name, "disposable", st)
        if yes(d.get("Role_Based")) or st == "role-based":
            return _result(self.name, "role_account", st)
        if yes(d.get("catch_all")):
            return _result(self.name, "catch_all", st)
        mapped = {"valid": "safe", "invalid": "invalid", "catch-all": "catch_all",
                  "catchall": "catch_all", "unknown": "unknown", "disposable": "disposable",
                  "grey-listed": "unknown", "greylisted": "unknown"}.get(st)
        if not mapped:
            raise ToolUnavailable(f"myemailverifier: unknown Status {st!r}")
        if mapped == "safe" and yes(d.get("Greylisted")):
            mapped = "unknown"
        return _result(self.name, mapped, st)


class MailboxValidator:
    """GET api.mailboxvalidator.com/v2/validation/single (mailboxvalidator.com)."""
    name, gap = "mailboxvalidator", 0.5

    def __init__(self):
        self.key = os.getenv("MAILBOXVALIDATOR_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.mailboxvalidator.com/v2/validation/single", timeout=60,
                         params={"key": self.key, "email": email, "format": "json"})
        if r.status_code != 200:
            try:
                err = r.json().get("error", {})
            except ValueError:
                err = {}
            if str(err.get("error_code")) == "10004":
                raise ToolUnavailable("mailboxvalidator: out of credits")
            _json(r, self.name)
        d = _json(r, self.name)
        if "error" in d:
            raise ToolUnavailable(f"mailboxvalidator: {d['error']}")
        if "status" not in d:
            raise ToolUnavailable("mailboxvalidator: reply had no status")
        raw = f"status={d.get('status')} catchall={d.get('is_catchall')} smtp={d.get('is_smtp')}"
        if d.get("is_disposable") is True:
            return _result(self.name, "disposable", raw)
        if d.get("is_role") is True:
            return _result(self.name, "role_account", raw)
        if d.get("is_catchall") is True:
            return _result(self.name, "catch_all", raw)
        if d.get("status") is True:
            # only "valid" when the catch-all test actually ran and said no
            return _result(self.name, "safe" if d.get("is_catchall") is False else "unknown", raw)
        if d.get("is_smtp") is False or d.get("is_verified") is False:
            return _result(self.name, "invalid", raw)
        return _result(self.name, "unknown", raw)


class HunterVerify:
    """GET api.hunter.io/v2/email-verifier (hunter.io/api-documentation/v2)."""
    name, gap = "hunter", 0.2
    cost = 0.5          # Hunter: 0.5 credit per verification

    def __init__(self):
        self.key = os.getenv("HUNTER_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.hunter.io/v2/email-verifier", timeout=60,
                         params={"email": email, "api_key": self.key})
        if r.status_code == 202:
            raise ToolUnavailable("hunter: still checking (try again later)")
        d = (_json(r, self.name) or {}).get("data") or {}
        st = d.get("status")
        mapped = {"valid": "safe", "invalid": "invalid", "accept_all": "catch_all",
                  "disposable": "disposable", "unknown": "unknown", "webmail": "unknown"}.get(st)
        if not mapped:
            raise ToolUnavailable(f"hunter: unknown status {st!r}")
        if d.get("accept_all") and mapped == "safe":
            mapped = "catch_all"
        return _result(self.name, mapped, st)


class ZeroBounceVerify:
    name, gap = "zerobounce", 0.2

    def __init__(self):
        from finders import ZeroBounce
        self.zb = ZeroBounce()

    def verify(self, email):
        try:
            d = self.zb.verify(email)
        except (ValueError, requests.RequestException) as e:
            raise ToolUnavailable(f"zerobounce: {type(e).__name__}")
        return _result(self.name, d["status"], d.get("zerobounce_status"))


class Emailable:
    """GET api.emailable.com/v1/verify (emailable.com/docs/api)."""
    name, gap = "emailable", 0.3

    def __init__(self):
        self.key = os.getenv("EMAILABLE_API_KEY", "").strip()

    def verify(self, email):
        for attempt in range(3):
            r = requests.get("https://api.emailable.com/v1/verify", timeout=60,
                             params={"email": email, "api_key": self.key, "accept_all": "true"})
            if r.status_code != 249:              # 249 = still checking, try again shortly
                break
            time.sleep(5)
        if r.status_code == 249:
            return _result(self.name, "unknown", "still_checking")
        d = _json(r, self.name)
        st = d.get("state")
        if st not in ("deliverable", "undeliverable", "risky", "unknown"):
            raise ToolUnavailable(f"emailable: unknown state {st!r}")
        if d.get("accept_all") is True:
            return _result(self.name, "catch_all", st)
        if d.get("disposable") is True:
            return _result(self.name, "disposable", st)
        if d.get("role") is True:
            return _result(self.name, "role_account", st)
        return _result(self.name, {"deliverable": "safe", "undeliverable": "invalid"}.get(
            st, "unknown"), st)


class Bouncify:
    """GET api.bouncify.io/v1/verify (bouncify.io/email-validation-api.html)."""
    name, gap = "bouncify", 0.3

    def __init__(self):
        self.key = os.getenv("BOUNCIFY_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.bouncify.io/v1/verify", timeout=60,
                         params={"apikey": self.key, "email": email})
        d = _json(r, self.name)
        st = d.get("result")
        mapped = {"deliverable": "safe", "undeliverable": "invalid", "accept_all": "catch_all",
                  "unknown": "unknown"}.get(st)
        if not mapped:
            raise ToolUnavailable(f"bouncify: unknown result {st!r}")
        if d.get("accept_all") in (True, 1, "true") and mapped == "safe":
            mapped = "catch_all"
        return _result(self.name, mapped, st)


class MillionVerifier:
    """GET api.millionverifier.com/api/v3/ (developer.millionverifier.com)."""
    name, gap = "millionverifier", 0.3

    def __init__(self):
        self.key = os.getenv("MILLIONVERIFIER_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.millionverifier.com/api/v3/", timeout=60,
                         params={"api": self.key, "email": email, "timeout": 20})
        d = _json(r, self.name)
        if d.get("error"):
            raise ToolUnavailable(f"millionverifier: {d['error']}")
        st = d.get("result")
        mapped = {"ok": "safe", "invalid": "invalid", "catch_all": "catch_all",
                  "unknown": "unknown", "disposable": "disposable"}.get(st)
        if not mapped:
            raise ToolUnavailable(f"millionverifier: unknown result {st!r}")
        if mapped == "safe" and d.get("role") is True:
            mapped = "role_account"
        return _result(self.name, mapped, st)


class Bouncer:
    """GET api.usebouncer.com/v1.1/email/verify (docs.usebouncer.com)."""
    name, gap = "bouncer", 0.3

    def __init__(self):
        self.key = os.getenv("BOUNCER_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.usebouncer.com/v1.1/email/verify", timeout=60,
                         params={"email": email}, headers={"x-api-key": self.key})
        d = _json(r, self.name)
        st = d.get("status")
        if st not in ("deliverable", "risky", "undeliverable", "unknown"):
            raise ToolUnavailable(f"bouncer: unknown status {st!r}")
        accept_all = str((d.get("domain") or {}).get("acceptAll", "")).lower()
        if accept_all == "yes":
            return _result(self.name, "catch_all", st)
        if st == "deliverable" and accept_all == "no":
            return _result(self.name, "safe", st)
        return _result(self.name, "invalid" if st == "undeliverable" else "unknown", st)


def _tf(v):
    return str(v).strip().lower() == "true"


class QuickEmailVerification:
    """GET api.quickemailverification.com/v1/verify?email=&apikey= (docs.quickemailverification.com)."""
    name, gap = "quickemailverification", 0.3

    def __init__(self):
        self.key = os.getenv("QUICKEMAILVERIFICATION_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.quickemailverification.com/v1/verify", timeout=60,
                         params={"email": email, "apikey": self.key})
        d = _json(r, self.name)
        res = d.get("result")
        if res not in ("valid", "invalid", "unknown"):
            raise ToolUnavailable(f"quickemailverification: unknown result {res!r}")
        if _tf(d.get("disposable")):
            return _result(self.name, "disposable", res)
        if _tf(d.get("role")):
            return _result(self.name, "role_account", res)
        if _tf(d.get("accept_all")):
            return _result(self.name, "catch_all", res)
        if res == "valid" and _tf(d.get("safe_to_send")):
            return _result(self.name, "safe", res)
        return _result(self.name, "invalid" if res == "invalid" else "unknown", res)


class Bounceless:
    """POST api.bounceless.io/v1/verify, header X-Api-Key (docs.bounceless.io)."""
    name, gap = "bounceless", 0.3
    MAP = {"DELIVERABLE": "safe", "CATCH_ALL": "catch_all", "ROLE": "role_account",
           "DISPOSABLE": "disposable", "MAILBOX_FULL": "unknown", "SPAMTRAP": "invalid",
           "RISKY_SPAMTRAP": "invalid", "BLACKLISTED": "invalid", "GREYLISTED": "unknown",
           "TRANSIENT": "unknown", "UNKNOWN": "unknown", "UNKNOWN_WEBMAIL": "unknown"}

    def __init__(self):
        self.key = os.getenv("BOUNCELESS_API_KEY", "").strip()

    def verify(self, email):
        import uuid
        r = requests.post("https://api.bounceless.io/v1/verify", timeout=90,
                          json={"email": email},
                          headers={"X-Api-Key": self.key, "Idempotency-Key": str(uuid.uuid4())})
        if r.status_code == 202:
            raise ToolUnavailable("bounceless: still working on it (try again later)")
        d = _json(r, self.name)
        v = ((d.get("presend") or {}).get("verdict")
             or (d.get("decision") or {}).get("v2State") or "").upper()   # real replies use v2State
        if v.startswith("UNDELIVERABLE"):
            return _result(self.name, "invalid", v)
        if v not in self.MAP:
            raise ToolUnavailable(f"bounceless: unknown verdict {v!r}")
        return _result(self.name, self.MAP[v], v)


class Verimail:
    """POST api.verimail.io/v3/verify, Authorization: Bearer (verimail.io/docs/v3)."""
    name, gap = "verimail", 0.3

    def __init__(self):
        self.key = os.getenv("VERIMAIL_API_KEY", "").strip()

    def verify(self, email):
        r = requests.post("https://api.verimail.io/v3/verify", timeout=60, data={"email": email},
                          headers={"Authorization": f"Bearer {self.key}"})
        d = _json(r, self.name)
        v, flags = d.get("verdict"), d.get("flags") or {}
        if v not in ("deliverable", "undeliverable", "risky", "unknown"):
            raise ToolUnavailable(f"verimail: unknown verdict {v!r}")
        if flags.get("disposable"):
            return _result(self.name, "disposable", v)
        if flags.get("role_account"):
            return _result(self.name, "role_account", v)
        if flags.get("catch_all") or "catch_all" in str(d.get("reason", "")):
            return _result(self.name, "catch_all", v)
        return _result(self.name, {"deliverable": "safe", "undeliverable": "invalid"}.get(v, "unknown"), v)


class DeBounce:
    """GET api.debounce.io/v1/?api=&email= (developers.debounce.com)."""
    name, gap = "debounce", 0.3

    def __init__(self):
        self.key = os.getenv("DEBOUNCE_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.debounce.io/v1/", timeout=60,
                         params={"api": self.key, "email": email})
        d = _json(r, self.name)
        db = d.get("debounce") or {}
        res = db.get("result")
        if res not in ("Invalid", "Risky", "Safe to Send", "Unknown"):
            raise ToolUnavailable(f"debounce: unknown result {res!r}")
        if str(db.get("role")).lower() == "true":
            return _result(self.name, "role_account", res)
        if "accept" in str(db.get("reason", "")).lower():
            return _result(self.name, "catch_all", res)
        # "Risky" isn't defined further in DeBounce's docs → never counted as valid
        return _result(self.name, {"Safe to Send": "safe", "Invalid": "invalid"}.get(res, "unknown"), res)


class Byteplant:
    """GET api.email-validator.net/api/verify?EmailAddress=&APIKey= (byteplant.com/email-validator)."""
    name, gap = "byteplant", 0.3
    SAFE, CATCH, ROLE, DISP = {200}, {207, 215}, {308}, {305}
    INVALID = {401, 404, 406, 410, 414, 302, 303, 409, 420}
    UNKNOWN = {114, 118, 313, 314, 317, 413}

    def __init__(self):
        self.key = os.getenv("BYTEPLANT_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.email-validator.net/api/verify", timeout=60,
                         params={"EmailAddress": email, "APIKey": self.key})
        d = _json(r, self.name)
        try:
            code = int(d.get("status"))
        except (TypeError, ValueError):
            raise ToolUnavailable("byteplant: reply had no status code")
        if code == 119:
            raise ToolUnavailable("byteplant: out of credits (API key invalid or depleted)")
        for group, st in ((self.SAFE, "safe"), (self.CATCH, "catch_all"), (self.ROLE, "role_account"),
                          (self.DISP, "disposable"), (self.INVALID, "invalid"), (self.UNKNOWN, "unknown")):
            if code in group:
                return _result(self.name, st, code)
        raise ToolUnavailable(f"byteplant: unknown status code {code}")


class CaptainVerify:
    """GET api.captainverify.com/v2/verify?apikey=&email= (captainverify.com/api.html)."""
    name, gap = "captainverify", 1.3                 # site: 50 checks per minute

    def __init__(self):
        self.key = os.getenv("CAPTAINVERIFY_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://api.captainverify.com/v2/verify", timeout=60,
                         params={"apikey": self.key, "email": email})
        d = _json(r, self.name)
        res = d.get("result")
        if res not in ("valid", "invalid", "risky", "unknown"):
            raise ToolUnavailable(f"captainverify: unknown result {res!r}")
        if res == "unknown" and str(d.get("credits")) == "0":
            raise ToolUnavailable("captainverify: out of credits")
        if d.get("disposable"):
            return _result(self.name, "disposable", res)
        if d.get("role"):
            return _result(self.name, "role_account", res)
        if d.get("ok4all"):
            return _result(self.name, "catch_all", res)
        if res == "valid" and not d.get("risky"):
            return _result(self.name, "safe", res)
        return _result(self.name, "invalid" if res == "invalid" else "unknown", res)


class EmailVerifyIO:
    """GET app.emailverify.io/api/v1/validate?key=&email= (emailverify.io/api/docs).
    Only 'valid'/'invalid' are documented → anything else is never counted as valid."""
    name, gap = "emailverifyio", 0.3

    def __init__(self):
        self.key = os.getenv("EMAILVERIFYIO_API_KEY", "").strip()

    def verify(self, email):
        r = requests.get("https://app.emailverify.io/api/v1/validate", timeout=60,
                         params={"key": self.key, "email": email})
        d = _json(r, self.name)
        st = str(d.get("status") or "").strip().lower().replace("-", "_").replace(" ", "_")
        if "credits" in str(d).lower() and not st:
            raise ToolUnavailable("emailverifyio: out of credits")
        mapped = {"valid": "safe", "invalid": "invalid", "catch_all": "catch_all",
                  "catchall": "catch_all", "unknown": "unknown", "role_based": "role_account",
                  "disposable": "disposable", "do_not_mail": "invalid", "skipped": "unknown"}.get(st)
        if not mapped:
            raise ToolUnavailable(f"emailverifyio: unknown status {st!r}")
        return _result(self.name, mapped, st)


TOOLS = {c.name: c for c in (Verifalia, MyEmailVerifier, MailboxValidator, HunterVerify,
                             ZeroBounceVerify, Emailable, Bouncify, MillionVerifier, Bouncer,
                             QuickEmailVerification, Bounceless, Verimail, DeBounce, Byteplant,
                             CaptainVerify, EmailVerifyIO)}


class VerifierPool:
    """Every API verifier with keys in .env and free credits left, in config order."""

    def __init__(self, finder_credits=None):
        self.credits = VerifierCredits()
        self.finder_credits = finder_credits       # Hunter shares credits with its finder
        self.tools = []
        for t in load_config():
            if t["how"] != "api" or t["tool"] not in TOOLS:
                continue
            keys = [k for k in t["env_keys"].split(";") if k]
            if keys and all(os.getenv(k, "").strip() for k in keys):
                self.tools.append(TOOLS[t["tool"]]())
        self.last = {}
        self.skip = set()          # tools that failed this run (not saved: try again next run)
        self.notes = []

    def left(self, tool):
        n = self.credits.left(tool.name)
        if tool.name == "hunter" and self.finder_credits is not None:
            n = min(n, int(self.finder_credits.left("hunter") / HunterVerify.cost))
        return n

    def total_left(self):
        return {t.name: self.left(t) for t in self.tools}

    def verify(self, email, lock):
        """Try each tool in order. Returns (dict, tool name) or raises ToolUnavailable."""
        for tool in self.tools:
            with lock:
                if tool.name in self.skip or self.left(tool) <= 0:
                    continue
                self.credits.spend(tool.name)            # reserve before calling
                if tool.name == "hunter" and self.finder_credits is not None:
                    self.finder_credits.spend("hunter", HunterVerify.cost)
                wait = tool.gap - (time.time() - self.last.get(tool.name, 0))
                self.last[tool.name] = time.time() + max(wait, 0)
            if wait > 0:
                time.sleep(wait)
            try:
                d = tool.verify(email)
            except (ToolUnavailable, requests.RequestException) as e:
                msg = str(e) if isinstance(e, ToolUnavailable) else f"{tool.name}: {type(e).__name__}"
                with lock:
                    self.skip.add(tool.name)
                    self.credits.data[tool.name]["used"] -= 1      # not charged
                    if "day_used" in self.credits.data[tool.name]:
                        self.credits.data[tool.name]["day_used"] -= 1
                    self.credits.run_used[tool.name] -= 1
                    if tool.name == "hunter" and self.finder_credits is not None:
                        self.finder_credits.spend("hunter", -HunterVerify.cost)
                    if "out of credits" in msg:
                        self.credits.exhaust(tool.name)            # until its next reset
                    self.notes.append(msg)
                continue
            return d, tool.name
        raise ToolUnavailable("all free verifiers are used up for now")
