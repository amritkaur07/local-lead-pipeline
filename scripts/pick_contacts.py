"""
Phase 3b — Choose each clinic's main decision-maker from the crawled website snippets.

AI is used here, but never a paid AI API (project rule 1). Batches are at most 50 clinics.

    python scripts/pick_contacts.py prepare [--limit 50] [--names "Muse,Look Lab"]
        → writes data/contact_batches/batch_XXX_input.json

    Then EITHER ask Claude Code in-session: "pick contacts for batch_XXX"
        (it reads the input + config/contact_prompt.md and writes batch_XXX_output.json)
    OR, if the `claude` command is installed:
        python scripts/pick_contacts.py run batch_XXX

    python scripts/pick_contacts.py apply batch_XXX
        → checks the answers and fills BLANK contact cells in data/discovered.csv.
          Names that don't literally appear in the website text are rejected.
          A personal email found on the website is used only if it matches the
          contact's name; other personal emails are kept as pattern hints for Phase 4.
"""

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_FILE = PROJECT_DIR / "data" / "discovered.csv"
CRAWL_DIR = PROJECT_DIR / "data" / "crawl"
BATCH_DIR = PROJECT_DIR / "data" / "contact_batches"
PROMPT_FILE = PROJECT_DIR / "config" / "contact_prompt.md"
HINTS_FILE = PROJECT_DIR / "data" / "email_pattern_hints.csv"
MAX_BATCH = 50
ROLES = {"owner_founder", "ceo", "medical_director", "manager", "other"}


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


def batch_paths(name):
    name = name.replace("_input.json", "").replace("_output.json", "")
    return BATCH_DIR / f"{name}_input.json", BATCH_DIR / f"{name}_output.json"


def ids_in_open_batches(pattern="*_input.json"):
    """Clinics already in any batch (open, or done — including 'no clear person'),
    so they're never offered twice."""
    ids = set()
    for f in BATCH_DIR.glob(pattern):
        ids |= {c["place_id"] for c in json.loads(f.read_text())["clinics"]}
    return ids


def prepare(args):
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    rows = read_rows()
    # --deep: clinics re-read by `crawl_websites.py --deep` (no full name before);
    # each is offered once more, in a deep_XXX batch.
    busy = ids_in_open_batches("deep_*_input.json" if args.deep else "*_input.json")
    picked = []
    for r in rows:
        if r["place_id"] in busy:
            continue
        if args.deep:
            if r.get("contact_first_name") and r.get("contact_last_name"):
                continue
        elif r.get("contact_first_name"):
            continue
        if args.names and not any(p.strip().lower() in r["business_name"].lower()
                                  for p in args.names.split(",") if p.strip()):
            continue
        f = CRAWL_DIR / f"{r['place_id']}.json"
        if not f.exists():
            continue
        crawl = json.loads(f.read_text())
        if crawl.get("status") != "ok" or not crawl.get("snippets"):
            continue
        if args.deep and not crawl.get("deep"):
            continue
        picked.append({"place_id": r["place_id"], "business_name": r["business_name"],
                       "website": r["website"], "snippets": crawl["snippets"]})
        if len(picked) >= min(args.limit, MAX_BATCH):
            break
    if not picked:
        print("Nothing to prepare: no crawled clinics are waiting for a contact.")
        return
    kind = "deep" if args.deep else "batch"
    n = len(list(BATCH_DIR.glob(f"{kind}_*_input.json"))) + 1
    name = f"{kind}_{n:03d}"
    inp, _ = batch_paths(name)
    inp.write_text(json.dumps({"instructions": PROMPT_FILE.read_text(), "clinics": picked},
                              indent=1))
    print(f"Prepared {name} with {len(picked)} clinics → {inp.relative_to(PROJECT_DIR)}")
    print(f'Next: ask Claude Code "pick contacts for {name}", '
          f"then: python scripts/pick_contacts.py apply {name}")


def run(args):
    inp, out = batch_paths(args.batch)
    if not shutil.which("claude"):
        sys.exit("The `claude` command isn't installed. Ask Claude Code in-session instead: "
                 f'"pick contacts for {args.batch}".')
    if out.exists():
        sys.exit(f"{out.name} already exists — nothing to do (delete it to redo).")
    data = json.loads(inp.read_text())
    prompt = data["instructions"] + "\n\nCLINICS:\n" + json.dumps(data["clinics"], indent=1)
    res = subprocess.run(["claude", "-p"], input=prompt, capture_output=True, text=True,
                         timeout=900)
    m = re.search(r"\[.*\]", res.stdout, re.S)
    if res.returncode != 0 or not m:
        sys.exit(f"claude -p did not return a JSON list. {res.stderr[:300]}")
    answers = json.loads(m.group(0))
    out.write_text(json.dumps(answers, indent=1))
    print(f"Saved {len(answers)} answers → {out.relative_to(PROJECT_DIR)}")


def norm(s):
    return re.sub(r"[^a-z]", "", (s or "").lower())


def apply(args):
    inp, out = batch_paths(args.batch)
    if not out.exists():
        sys.exit(f"{out.name} not found yet.")
    clinics = {c["place_id"]: c for c in json.loads(inp.read_text())["clinics"]}
    answers = json.loads(out.read_text())
    rows = read_rows()
    by_id = {r["place_id"]: r for r in rows}
    filled = rejected = empty = emails = 0
    hints = []

    for a in answers:
        pid = a.get("place_id")
        if pid not in clinics or pid not in by_id:
            continue
        row, source_text = by_id[pid], norm(" ".join(s["text"] for s in clinics[pid]["snippets"]))
        first, last = (a.get("first_name") or "").strip(), (a.get("last_name") or "").strip()
        crawl = json.loads((CRAWL_DIR / f"{pid}.json").read_text())
        personal = [e["email"] for e in crawl.get("personal_emails", [])]

        if not first:
            empty += 1
        elif row.get("contact_first_name") and norm(row["contact_first_name"]) != norm(first):
            print(f"  SKIPPED (first name differs from the one on file): "
                  f"{row['business_name']}: {first} {last}")
        elif norm(first) not in source_text or (last and norm(last) not in source_text):
            rejected += 1
            print(f"  REJECTED (name not in website text): {row['business_name']}: {first} {last}")
        else:
            role = a.get("role") if a.get("role") in ROLES else "other"
            for col, val in [("contact_first_name", first), ("contact_last_name", last),
                             ("contact_title", a.get("title", "")), ("contact_role", role),
                             ("contact_credentials", a.get("credentials", "")),
                             ("contact_source_url", a.get("source_url", "")),
                             ("other_staff", a.get("other_staff", ""))]:
                if not row.get(col) and val:
                    row[col] = val.strip()
            filled += 1
            # use a website email only if it clearly belongs to this person
            f_, l_ = norm(first), norm(last)
            for e in personal:
                local = norm(e.split("@")[0])
                if (len(f_) >= 3 and f_ in local) or (len(l_) >= 3 and l_ in local):
                    if not row.get("email"):
                        row.update(email=e, email_source="website", email_status="not_checked")
                        emails += 1
                    break
        # Emails that match a named person teach us the domain's pattern (for Phase 4).
        # Others (e.g. coralgables@ location mailboxes) are ignored.
        names = re.findall(r"[a-z]{3,}", " ".join([first, last, a.get("other_staff", "")]).lower())
        for e in personal:
            local = norm(e.split("@")[0])
            if any(n in local for n in names):
                hints.append({"place_id": pid, "business_name": row["business_name"], "email": e})

    write_rows(rows)
    if hints:
        new = not HINTS_FILE.exists()
        known = set() if new else {r["email"] for r in csv.DictReader(open(HINTS_FILE))}
        with open(HINTS_FILE, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["place_id", "business_name", "email"])
            if new:
                w.writeheader()
            w.writerows(h for h in hints if h["email"] not in known)
    out.with_name(out.name.replace("_output", "_applied")).write_text("done")
    print(f"\n{args.batch}: contacts filled {filled}, no clear person {empty}, "
          f"rejected {rejected}, website emails matched to contact {emails}.")


def main():
    ap = argparse.ArgumentParser(description="Pick each clinic's main decision-maker.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--limit", type=int, default=MAX_BATCH)
    p.add_argument("--names")
    p.add_argument("--deep", action="store_true",
                   help="offer clinics re-read by crawl_websites.py --deep")
    for c in ("run", "apply"):
        sub.add_parser(c).add_argument("batch")
    args = ap.parse_args()
    {"prepare": prepare, "run": run, "apply": apply}[args.cmd](args)


if __name__ == "__main__":
    main()
