"""
Manual email checks for free verifiers with no free API (Mailsfinder 100/day, and the
one-time credits of Clearout, DeBounce, EmailListVerify, Email Hippo) — see
config/verifiers.csv, rows with how = manual.

    python scripts/manual_verify.py export                 # default tool: mailsfinder
    python scripts/manual_verify.py export --tool clearout
    python scripts/manual_verify.py export --all           # one file per manual tool you signed up for
                                                           # (MANUAL_VERIFIERS in .env), sized to its free checks
        → data/manual_verify/<date>_<tool>_upload.csv  (one column: email)
          Upload it on the tool's website, run the check, download the results CSV.

    python scripts/manual_verify.py import <results.csv> --tool mailsfinder
        → reads the tool's results (any file with an email column and a
          status/result column) and fills email_status, email_checked_on,
          email_verified_by, send_list and ready_to_send (YES only for valid).

Only addresses the waterfall saved as "not_checked" are exported: one best guess per
person, never on a domain already known to be catch-all. An address is offered again only if no result came back within 2 days.
"""

import argparse
import csv
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import find_emails as fe  # noqa: E402
from verifiers import VerifierCredits, load_config  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent
from dotenv import load_dotenv  # noqa: E402
load_dotenv(PROJECT_DIR / ".env")
OUT_DIR = PROJECT_DIR / "data" / "manual_verify"

VALUE_MAP = {
    "safe": ["valid", "deliverable", "ok", "safe", "safe_to_send", "good", "verified"],
    "invalid": ["invalid", "undeliverable", "bad", "does_not_exist", "not_exist", "bounce",
                "rejected", "syntax_error", "invalid_syntax", "mailbox_not_found"],
    "catch_all": ["catch_all", "catchall", "accept_all", "acceptall", "accept_all_email"],
    "unknown": ["unknown", "risky", "unverifiable", "retry_later", "greylisted", "timeout",
                "inbox_full", "spamtrap", "unverified"],
    "role_account": ["role", "role_based", "role_account"],
    "disposable": ["disposable"],
}
NORMAL = {v: k for k, vals in VALUE_MAP.items() for v in vals}


def normalise(value):
    v = re.sub(r"[\s\-]+", "_", (value or "").strip().lower())
    return NORMAL.get(v)


def manual_tools():
    return {t["tool"]: t for t in load_config() if t["how"] == "manual"}


def exported_before(days=2):
    """Addresses exported in the last `days` days (older unanswered ones are offered
    again, in case a results file was never imported)."""
    seen, cutoff = set(), (date.today() - timedelta(days=days)).isoformat()
    for f in OUT_DIR.glob("*_upload*.csv"):
        if f.name[:10] > cutoff:
            seen |= {r["email"] for r in csv.DictReader(open(f, newline=""))}
    return seen


def export(args):
    """One upload CSV per manual tool, each sized to that tool's free checks left;
    an address goes into exactly one file. --all = every manual tool, in config order."""
    tools = manual_tools()
    signed_up = [t.strip() for t in os.getenv("MANUAL_VERIFIERS", "mailsfinder").split(",") if t.strip()]
    chosen = [t for t in tools if t in signed_up] if args.all else [args.tool]
    for t in chosen:
        if t not in tools:
            sys.exit(f"Unknown manual tool {t!r}. Choose from: {', '.join(tools)}")
    credits = VerifierCredits()
    rows = fe.read_rows()
    known = fe.load_domain_status()
    done = exported_before()
    todo = [r for r in rows
            if r.get("email") and r.get("email_status") == "not_checked"
            and not r.get("email_checked_on") and r.get("contact_last_name")
            and r["email"] not in done
            and known.get(r["email"].split("@")[1], {}).get("status") != "catch_all"]
    todo.sort(key=fe.priority)
    if not todo:
        print("Nothing to export: no saved best guesses are waiting for a check.")
        return
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    made = []
    for tool in chosen:
        room = credits.left(tool)
        if args.limit:
            room = min(room, args.limit)
        if room <= 0 or not todo:
            continue
        part, todo = todo[:room], todo[room:]
        path = OUT_DIR / f"{date.today().isoformat()}_{tool}_upload.csv"
        n = 1
        while path.exists():
            n += 1
            path = OUT_DIR / f"{date.today().isoformat()}_{tool}_upload_{n}.csv"
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["email"])
            w.writerows([r["email"]] for r in part)
        credits.spend(tool, len(part))
        made.append((tool, len(part), path))
    credits.save()
    if not made:
        print("No manual tool has free checks left right now — try again after one resets.")
        return
    print(f"Tonight's manual upload files ({sum(n for _, n, _ in made)} addresses):")
    for tool, n, path in made:
        t = tools[tool]
        print(f"  {tool:<16} {n:>4} addresses → {path.relative_to(PROJECT_DIR)}   upload at {t.get('signup_url', '')}")
    if todo:
        print(f"  ({len(todo)} more wait for tomorrow — all manual free checks are used.)")
    print("After each check, download the results CSV and run:\n"
          "  python scripts/manual_verify.py import <results file> --tool <tool>")


def find_column(header, words):
    for h in header:
        if any(w in h.lower() for w in words):
            return h
    return None


def import_(args):
    path = Path(args.file).expanduser()
    if not path.exists():
        sys.exit(f"File not found: {path}")
    results = list(csv.DictReader(open(path, newline="", encoding="utf-8-sig")))
    if not results:
        sys.exit("The results file is empty.")
    header = list(results[0].keys())
    email_col = find_column(header, ["email"])
    status_col = find_column([h for h in header if h != email_col],
                             ["status", "result", "state", "verdict", "category"])
    if not email_col or not status_col:
        sys.exit(f"Couldn't find an email column and a status column in: {header}")

    rows = fe.read_rows()
    by_email = {r["email"].lower(): r for r in rows if r.get("email")}
    domains = fe.load_domain_status()
    today = date.today().isoformat()
    counts, odd, log = {}, set(), []
    for x in results:
        email = (x.get(email_col) or "").strip().lower()
        r = by_email.get(email)
        if not r or r.get("email_status") != "not_checked" or r.get("email_checked_on"):
            continue
        raw = x.get(status_col, "")
        st = normalise(raw)
        if not st:
            odd.add(raw)
            continue
        status = {"safe": "valid", "catch_all": "catch_all", "unknown": "unknown"}.get(
            st, "not_found")
        r["email_status"], r["email_checked_on"] = status, today
        r["email_verified_by"] = f"{args.tool} (manual)"
        r["send_list"] = {"valid": "verified", "catch_all": "catch_all"}.get(status, "")
        r["ready_to_send"] = "YES" if status == "valid" else "NO"
        if status == "not_found":
            r["email"] = ""
        if status == "catch_all":
            domains.setdefault(email.split("@")[1], {"status": "catch_all",
                                                     "source": args.tool, "date": today})
        counts[status] = counts.get(status, 0) + 1
        log.append({"date": today, "place_id": r["place_id"], "business_name": r["business_name"],
                    "email_tried": email, "reoon_status": f"{args.tool}:{st}", "score": "",
                    "cached": "manual"})
    fe.write_rows(rows)
    fe.save_domain_status(domains)
    fe.append_log(log)
    print(f"Imported {sum(counts.values())} results from {args.tool}: {counts}")
    if odd:
        print(f"Left unchecked — status values I don't recognise: {sorted(odd)} "
              f"(tell Claude, so they can be mapped)")
    if args.tool == "mailsfinder" and counts.get("valid"):
        print("Note: Mailsfinder shows no catch-all result, so a few of its 'valid' "
              "addresses may be on catch-all domains. They are marked email_verified_by = "
              "'mailsfinder (manual)' so you can watch their bounces.")
    print(f"Total ready to send: {sum(r.get('ready_to_send') == 'YES' for r in rows)}")


def main():
    ap = argparse.ArgumentParser(description="Manual CSV email checks.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--tool", default="mailsfinder")
    e.add_argument("--all", action="store_true", help="split across every manual tool with free checks left")
    e.add_argument("--limit", type=int)
    i = sub.add_parser("import")
    i.add_argument("file")
    i.add_argument("--tool", default="mailsfinder")
    args = ap.parse_args()
    {"export": export, "import": import_}[args.cmd](args)


if __name__ == "__main__":
    main()
