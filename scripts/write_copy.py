"""
Phase 6b — Personalised outreach copy for VERIFIED leads only (ready_to_send = YES).

    python scripts/write_copy.py prepare [--limit 10]   # builds a brief batch (≤50)
    →  Claude Code writes copy_XXX_output.json in-session (or `claude -p` later),
       following config/copy_prompt.md
    python scripts/write_copy.py apply copy_XXX          # checks every text, then saves
    python scripts/write_copy.py export                  # data/outreach.csv for the sender

The brief holds only saved data: website text about the contact, services mentioned on the
site, Google rating + review count, the Facebook page intro, the Gemini result and the
competitors Gemini named. The checker rejects copy that breaks the rules: too long, links,
hype words, exclamation marks, numbers not in the brief, competitor names not in the
brief, claims about ChatGPT / AI Overviews, missing footer placeholders.
Nothing is sent — this project never sends email (rule 6).
"""

import argparse
import csv
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from find_emails import priority, read_rows, write_rows  # noqa: E402
from ai_visibility import OUT_DIR as AI_DIR, mentioned, named_in, merge_key, norm  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent
BATCH_DIR = PROJECT_DIR / "data" / "copy_batches"
CRAWL_DIR = PROJECT_DIR / "data" / "crawl"
RAW_FILE = PROJECT_DIR / "data" / "discovery_raw.csv"
PROMPT = PROJECT_DIR / "config" / "copy_prompt.md"
QUESTIONS = PROJECT_DIR / "config" / "ai_questions.txt"
OUTREACH = PROJECT_DIR / "data" / "outreach.csv"
MAX_BATCH = 50
FOOTER = ["{{UNSUBSCRIBE}}", "{{POSTAL_ADDRESS}}"]
import os
SENDER_NAME = os.getenv("SENDER_NAME", "{{SENDER_NAME}}")
LIMITS = {"first_line": 25, "email_body": 120, "followup_1": 75, "followup_2": 75,
          "followup_3": 50}
# Reviews the owner flagged as doubtful (count may belong to another business) — never used.
UNVERIFIED_REVIEWS = {"ChIJtRS0HVy32YgRsiZz9ho-xq4"}   # LUX MedSpa Brickell: 2,331 at 5.0
HYPE = r"\b(guarantee\w*|skyrocket\w*|dominat\w*|game[- ]?changer|explod\w*|revolutionar\w*|" \
       r"cutting[- ]edge|leading|best[- ]in[- ]class|10x|amazing|incredible|unlock\w*)\b|#1"
COPY_FIELDS = ["personal_details", "first_line", "email_subject", "email_body",
               "followup_1", "followup_2", "followup_3"]


def reviews():
    out = {}
    if RAW_FILE.exists():
        for r in csv.DictReader(open(RAW_FILE)):
            out[r["place_id"]] = (r.get("rating", ""), r.get("review_count", ""))
    return out


def facebook_intro(crawl):
    url = crawl.get("facebook_url")
    if not url:
        return ""
    p = PROJECT_DIR / "cache" / "apify" / "facebook" / (
        hashlib.sha256(url.lower().encode()).hexdigest()[:24] + ".json")
    return json.loads(p.read_text()).get("bio", "") if p.exists() else ""


STATE_NAMES = {"TX": "texas", "FL": "florida", "AZ": "arizona"}


def gemini_detail(r, city):
    """Per question: how many of its 2 answers named this clinic, and the test date."""
    f = AI_DIR / f"{norm(city).replace(' ', '_')}_{r['state'].lower()}.json"
    if not f.exists():
        return {}, ""
    data = json.loads(f.read_text())
    cw = set(norm(city).split()) | {r["state"].lower()} | {STATE_NAMES.get(r["state"], "")}
    per = {}
    for a in data["answers"]:
        per.setdefault(a["question"], [0, 0])
        per[a["question"]][1] += 1
        if mentioned(r, norm(a["answer"]), cw):
            per[a["question"]][0] += 1
    tested = max((a["asked_on"] for a in data["answers"]), default="")
    return {q: f"named in {h} of {n}" for q, (h, n) in per.items()}, tested


def botox_named_both(r, city, keyword="botox"):
    """Clinics Gemini named in BOTH answers to one question (never the lead itself)."""
    f = AI_DIR / f"{norm(city).replace(' ', '_')}_{r['state'].lower()}.json"
    if not f.exists():
        return []
    answers = [a for a in json.loads(f.read_text())["answers"] if keyword in a["question"].lower()]
    sets = [{merge_key(n): n for n in named_in(a["answer"])} for a in answers]
    if not sets:
        return []
    both = [k for k in sets[0] if all(k in s_ for s_ in sets[1:])]
    own = merge_key(r["business_name"])
    order = list(sets[0])
    return [sets[0][k] for k in sorted(both, key=order.index) if k != own]


def brief(r, rv):
    f = CRAWL_DIR / f"{r['place_id']}.json"
    crawl = json.loads(f.read_text()) if f.exists() else {}
    first = r["contact_first_name"].split()[0]
    about = [s for s in crawl.get("snippets", [])
             if first.lower() in s["text"].lower() and "structured data" not in s["text"]]
    rating, count = rv.get(r["place_id"], ("", ""))
    city = {"TX": "Austin", "FL": "Miami", "AZ": "Scottsdale"}.get(r["state"], r["city"])
    qs = [q.strip().replace("[city]", f"{city}, {r['state']}")
          for q in QUESTIONS.read_text().splitlines() if q.strip() and not q.startswith("#")]
    per_q, tested = gemini_detail(r, city)
    rating_display = (f"{float(rating):.1f}" if rating not in ("", None) else "")
    domain_ok = r.get("domain", "") and r.get("domain", "") in (r.get("website") or "")
    reviews_ok = bool(count) and domain_ok and r["place_id"] not in UNVERIFIED_REVIEWS
    return {
        "place_id": r["place_id"], "clinic": r["business_name"], "city": city,
        "gemini_tested_on": tested,
        "gemini_named_for": {q: v for q, v in per_q.items() if not v.startswith("named in 0")},
        "gemini_not_named_for": [q for q, v in per_q.items() if v.startswith("named in 0")],
        "state": r["state"], "clinic_city_on_google": r["city"],
        "contact_first_name": first, "contact_title": r["contact_title"],
        "contact_credentials": r["contact_credentials"],
        "ownership": r.get("ownership_type") or "independent (as far as we know)",
        "google_rating": rating, "google_rating_display": rating_display,
        "google_review_count": count if reviews_ok else "",
        "reviews_verified": reviews_ok,
        "gemini_botox_named_both_times": botox_named_both(r, city),
        "gemini_best_med_spa_named_both_times": botox_named_both(r, city, "best med spa"),
        "services_claimed_on_website": {k: v["quote"][:160] for k, v in
                                        (crawl.get("services_claimed") or {}).items()},
        "website_text_about_contact": [{"text": s["text"][:700], "source": s["url"]}
                                       for s in about[:4]],
        "facebook_page_intro": facebook_intro(crawl)[:400],
        "gemini_questions_asked_twice_each": qs,
        "gemini_result": r.get("ai_visibility", ""),
        "competitors_gemini_named": [c for c in (r.get("ai_competitors") or "").split("; ") if c],
    }


def prepare(args):
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    rows = read_rows()
    busy = set()
    for f in BATCH_DIR.glob("copy_*_input.json"):
        if not f.with_name(f.name.replace("_input", "_applied")).exists():
            busy |= {b["place_id"] for b in json.loads(f.read_text())["leads"]}
    dental = [r for r in rows if r.get("niche") == "dental" and r.get("ready_to_send") == "YES"
              and not r.get("email_body") and not r.get("copy_status")]
    for r in dental:
        r["copy_status"] = "held: dental — no dental offer yet"
    todo = [r for r in rows if r.get("ready_to_send") == "YES" and not r.get("email_body")
            and r["place_id"] not in busy and r.get("niche") != "dental"]
    if dental:
        write_rows(rows)
    missing_ai = [r["business_name"] for r in todo if not r.get("ai_visibility")]
    if missing_ai:
        sys.exit(f"Run scripts/ai_visibility.py first — no Gemini result yet for: "
                 f"{', '.join(missing_ai[:5])}…")
    held = [r for r in todo if re.match(r"Gemini: named in (\d+) of \1 ", r.get("ai_visibility", ""))]
    for r in held:
        r["copy_status"] = "held: Gemini already names them in every answer"
    if held:
        write_rows(rows)
        print(f"Held {len(held)} lead(s) Gemini already names in every answer: "
              + ", ".join(r["business_name"] for r in held))
    todo = [r for r in todo if r not in held]
    todo.sort(key=priority)
    todo = todo[:min(args.limit, MAX_BATCH)]
    if not todo:
        print("No verified leads waiting for copy.")
        return
    rv = reviews()
    n = len(list(BATCH_DIR.glob("copy_*_input.json"))) + 1
    name = f"copy_{n:03d}"
    (BATCH_DIR / f"{name}_input.json").write_text(json.dumps(
        {"instructions": PROMPT.read_text(), "leads": [brief(r, rv) for r in todo]}, indent=1))
    print(f"Prepared {name} with {len(todo)} verified leads → data/copy_batches/{name}_input.json")


# words in the copy → the service the clinic must claim on its own site (owner's rule)
SERVICE_WORDS = {
    r"\bbotox\b|dysport|xeomin|jeuveau|daxxify|neurotoxin|wrinkle relaxer": "botox",
    r"lip filler|lip injection|lip augmentation": "lip_filler",
    r"\bfillers?\b|juv[eé]derm|restylane": "dermal_filler",
    r"med ?spas?\b|medical spa": "med_spa",
    r"\bprp\b": "prp", r"sculptra": "sculptra",
    r"semaglutide|tirzepatide|weight loss": "semaglutide",
    r"micro-?needling": "microneedling", r"laser hair": "laser_hair_removal",
    r"\bfacials?\b|hydrafacial": "facials", r"\bpeels?\b": "chemical_peel",
    r"coolsculpting|body contouring": "body_contouring", r"\biv (therapy|drips?)\b": "iv_therapy",
}


def words(text):
    body = "\n".join(l for l in text.splitlines()
                     if l.strip() not in FOOTER + ["Best,", SENDER_NAME])
    return len(re.findall(r"\b[\w'’-]+\b", body))


def check(c, b):
    """Returns a list of problems (empty = OK)."""
    probs = []
    brief_text = json.dumps(b).lower()
    for k in COPY_FIELDS:
        if not (c.get(k) or "").strip():
            probs.append(f"{k} is empty")
    for k, lim in LIMITS.items():
        if words(c.get(k, "")) > lim:
            probs.append(f"{k} has {words(c.get(k, ''))} words (max {lim})")
    for k in ["email_body", "followup_1", "followup_2", "followup_3"]:
        t = c.get(k, "")
        if not all(f in t for f in FOOTER):
            probs.append(f"{k} is missing the footer placeholders")
        if "Best," not in t or SENDER_NAME not in t:
            probs.append(f"{k} is missing the 'Best, <sender>' sign-off")
    allt = " ".join(c.get(k, "") for k in COPY_FIELDS if k != "personal_details")
    if re.search(r"https?://|www\.|\.(com|net|online|io|co)\b", allt, re.I):
        probs.append("contains a link or web address")
    if "!" in allt:
        probs.append("contains an exclamation mark")
    if re.search(HYPE, allt, re.I):
        probs.append(f"hype word: {re.search(HYPE, allt, re.I).group(0)}")
    if re.search(r"chatgpt|ai overview|perplexity|\bai search\b", allt, re.I):
        probs.append("claims about tools we didn't test (only Gemini was tested)")
    m = re.match(r"Hi ([A-Z][\w'’-]+),", c.get("email_body", ""))
    if not m:
        probs.append("email doesn't open with 'Hi {first name},'")
    elif m.group(1) != b["contact_first_name"] and not (
            m.group(1)[0] == b["contact_first_name"][0] and m.group(1).lower() in brief_text):
        probs.append(f"greets '{m.group(1)}', not the contact's name or a nickname in the data")
    offer_text = re.sub(r"\b10[- ]minutes?\b", "", allt)      # the call length is our offer, not a claim
    for num in set(re.findall(r"\d[\d,.]*", offer_text)):
        n = num.rstrip(".,")
        if n and n not in brief_text and n.replace(",", "") not in brief_text:
            probs.append(f"number {n} isn't in the saved data")
    if not re.search(r"(asked|tested) gemini today", c.get("email_body", ""), re.I):
        probs.append("first email must say 'I asked Gemini today'")
    if re.search(r"\b(five|5) stars?\b|five-star", allt, re.I):
        probs.append("rating written as 'five stars' — use the exact rating, e.g. 5.0")
    for m in re.findall(r"\b\d\.\d\b", allt):
        if m != b.get("google_rating_display"):
            probs.append(f"rating {m} isn't the clinic's exact Google rating")
    if not b.get("reviews_verified") and re.search(r"\breviews?\b", allt, re.I) and \
            re.search(r"\d[\d,]*\s+(google\s+)?reviews", allt, re.I):
        probs.append("uses a review count that isn't verified for this clinic")
    if re.search(r"two or three|2 or 3|get the call|will (bring|get you|grow|increase|boost|drive)"
                 r"|more (patients|bookings|clients|business) for you|you'?re losing|\$\d", allt, re.I):
        probs.append("promise / unprovable claim (e.g. 'two or three', 'get the call', results, $)")
    botox = list(dict.fromkeys(x.lower() for x in b.get("gemini_botox_named_both_times", [])
                               + b.get("gemini_best_med_spa_named_both_times", [])))
    for m in re.findall(r"(?:sent me to|pointed me to|picked|named|recommended|gave me|answer:|picks were) ([^.\n]+)", allt):
        for name in re.split(r",\s*|\s+and\s+", m):
            name = name.strip().lower()
            if re.match(r"(other|another) clinics?|somewhere else|elsewhere|someone else", name):
                continue
            if name and botox and not any(name.split()[0] in x for x in botox):
                probs.append(f"'{name}' isn't a clinic Gemini named in both answers to that question")
    fu2_names = [x for x in botox if x in c.get("followup_2", "").lower()]
    if len(fu2_names) > 3:
        probs.append(f"follow-up 2 names {len(fu2_names)} competitors — keep it to the top 2–3")
    fus = " ".join(c.get(k, "") for k in ("followup_1", "followup_2", "followup_3")).lower()
    if "today" in fus:
        probs.append("follow-ups go out days later — say 'when I tested Gemini', not 'today'")
    if re.search(r"\b(every|all|most|many) (patients?|people|clients)\b|patients (see|are seeing|are told|get shown)"
                 r"|what (patients|people) see", allt, re.I):
        probs.append("implies it's what every patient sees")
    if b.get("gemini_named_for") and re.search(
            r"(didn'?t|did not|never) (come up|appear)|wasn'?t (in|named|mentioned)|not (named|mentioned)"
            r"|none of (the|its|my)", allt, re.I):
        probs.append("says not named, but Gemini DID name this clinic for: "
                     + ", ".join(b["gemini_named_for"]))
    claimed = set(b.get("services_claimed_on_website", {}))
    body_only = re.sub(r"aesthetic clinics?", "", allt, flags=re.I)
    for pat, svc in SERVICE_WORDS.items():
        m = re.search(pat, body_only, re.I)
        if m and svc not in claimed:
            probs.append(f"mentions '{m.group(0)}' but the clinic's website doesn't claim {svc}")
    comps = [x.lower() for x in b["competitors_gemini_named"]]
    for m in re.findall(r"Gemini (?:named|recommended|listed|mentioned|picked|suggested)\s+([^.\n]+)",
                        allt):
        if comps and not any(x.split()[0] in m.lower() for x in comps):
            probs.append(f"competitor not in the Gemini data: {m[:50]}")
    return probs


def middle(text):
    """The Gemini-result paragraph (3rd block), with names/cities swapped for markers."""
    parts = [p for p in text.split("\n\n") if p.strip()]
    return next((p for p in parts if "gemini today" in p.lower()), "")


def duplicate_middles(copies, briefs):
    seen, out = {}, {}
    for c in copies:
        b = briefs.get(c.get("place_id"))
        if not b:
            continue
        m = middle(c.get("email_body", ""))
        for x in [b["clinic"], b["city"], *b["competitors_gemini_named"]]:
            m = m.replace(x, "§")
        m = re.sub(r"\s+", " ", re.sub(r"§[^.,]*", "§", m)).strip().lower()
        if m in seen:
            out.setdefault(c["place_id"], []).append(
                f"middle paragraph is the same as {seen[m]}'s — word it differently")
        else:
            seen[m] = b["clinic"]
    return out


def apply(args):
    inp = BATCH_DIR / f"{args.batch}_input.json"
    out = BATCH_DIR / f"{args.batch}_output.json"
    briefs = {b["place_id"]: b for b in json.loads(inp.read_text())["leads"]}
    copies = json.loads(out.read_text())
    same = duplicate_middles(copies, briefs)
    rows = read_rows()
    by_id = {r["place_id"]: r for r in rows}
    ok = bad = 0
    for c in copies:
        b = briefs.get(c.get("place_id"))
        r = by_id.get(c.get("place_id"))
        if not b or not r:
            continue
        probs = check(c, b) + same.get(c.get("place_id"), [])
        if probs:
            bad += 1
            print(f"  ✗ {b['clinic']}: " + "; ".join(probs))
            continue
        if r.get("email_body") and not args.replace:
            continue                       # never overwrite copy unless asked (--replace)
        for k in COPY_FIELDS:
            r[k] = c[k].strip()
        r["copy_written_on"] = date.today().isoformat()
        ok += 1
    write_rows(rows)
    if not bad:
        out.with_name(out.name.replace("_output", "_applied")).write_text("done")
    print(f"\n{args.batch}: saved {ok}, rejected {bad} (fix and re-apply the rejected ones).")


def send_group(r):
    """1 independent → 2 multi-location → 3 chain or franchise (sent last)."""
    if r.get("ownership_type") == "chain":
        return 3
    f = CRAWL_DIR / f"{r['place_id']}.json"
    if f.exists() and "franchis" in json.dumps(json.loads(f.read_text()).get("snippets", [])).lower():
        return 3
    return 2 if r.get("ownership_type") == "multi_location" else 1


def export(args):
    rv = reviews()
    rows = [r for r in read_rows() if r.get("ready_to_send") == "YES" and r.get("email_body")]
    def verified_reviews(r):
        return 0 if r["place_id"] in UNVERIFIED_REVIEWS else int(rv.get(r["place_id"], ("", "0"))[1] or 0)
    rows.sort(key=lambda r: (send_group(r), -verified_reviews(r)))
    tested = {}
    for i, r in enumerate(rows, 1):
        r["send_order"] = i
        r["send_group"] = {1: "independent", 2: "multi-location", 3: "chain/franchise"}[send_group(r)]
        city = {"TX": "Austin", "FL": "Miami", "AZ": "Scottsdale"}.get(r["state"], r["city"])
        r["gemini_tested_on"] = gemini_detail(r, city)[1]
        tested[r["gemini_tested_on"]] = tested.get(r["gemini_tested_on"], 0) + 1
    cols = ["send_order", "send_group", "gemini_tested_on", "business_name", "city", "state", "contact_first_name", "contact_last_name",
            "contact_title", "email", "email_subject", "email_body", "followup_1",
            "followup_2", "followup_3", "personal_details", "ai_visibility", "ai_competitors",
            "copy_written_on"]
    with open(OUTREACH, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    # re-check every saved email against the LATEST Gemini results
    by_id = {r["place_id"]: r for r in read_rows()}
    stale = []
    for r in rows:
        b = brief(by_id[r["place_id"]], rv)
        probs = check({k: r.get(k, "") for k in COPY_FIELDS}, b)
        if probs:
            stale.append(f"{r['business_name']}: " + "; ".join(probs))
    for x in stale:
        print(f"⚠ re-check failed — rewrite before sending: {x}")
    print(f"Wrote {len(rows)} leads with copy to data/outreach.csv, in send order "
          f"(chains/franchises last). Nothing is sent.")
    today = date.today().isoformat()
    for d, n in tested.items():
        if d and d != today:
            print(f"⚠ {n} email(s) say 'when I tested Gemini today' but the test was on {d}. "
                  f"Send only on the test day, or re-run scripts/ai_visibility.py first.")


def main():
    ap = argparse.ArgumentParser(description="Outreach copy for verified leads.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--limit", type=int, default=10)
    a = sub.add_parser("apply")
    a.add_argument("batch")
    a.add_argument("--replace", action="store_true", help="overwrite copy already saved")
    sub.add_parser("export")
    args = ap.parse_args()
    {"prepare": prepare, "apply": apply, "export": export}[args.cmd](args)


if __name__ == "__main__":
    main()
