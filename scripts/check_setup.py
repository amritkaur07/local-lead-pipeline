"""
Checks that the project is set up correctly. Makes NO internet or API calls,
so it is always free to run.

    python scripts/check_setup.py
"""

import importlib
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
OK, WARN, FAIL = "  [OK]  ", "  [--]  ", "  [!!]  "
problems = 0


def show(status, msg):
    global problems
    if status == FAIL:
        problems += 1
    print(status + msg)


print("\nChecking project setup...\n")

# 1. Python version
if sys.version_info >= (3, 10):
    show(OK, f"Python {sys.version.split()[0]}")
else:
    show(FAIL, f"Python {sys.version.split()[0]} is too old — install Python 3.10 or newer")

# 2. Packages
for pkg, import_name in [("requests", "requests"), ("python-dotenv", "dotenv"),
                         ("beautifulsoup4", "bs4"), ("dnspython", "dns"),
                         ("gspread", "gspread"), ("google-auth", "google.auth")]:
    try:
        importlib.import_module(import_name)
        show(OK, f"package {pkg} installed")
    except ImportError:
        show(FAIL, f"package {pkg} missing — run: pip install -r requirements.txt")

# 3. .env exists and is protected by .gitignore
env_file = PROJECT_DIR / ".env"
gitignore = (PROJECT_DIR / ".gitignore").read_text() if (PROJECT_DIR / ".gitignore").exists() else ""
if ".env" in gitignore.splitlines():
    show(OK, ".env is listed in .gitignore (keys won't be uploaded)")
else:
    show(FAIL, ".env is NOT in .gitignore")

if not env_file.exists():
    show(FAIL, ".env not found — copy .env.example to .env and fill in your keys")
else:
    from dotenv import dotenv_values
    env = dotenv_values(env_file)

    def key_status(name, phase):
        val = (env.get(name) or "").strip()
        if val:
            # Never print the key itself — just the last 4 characters
            show(OK, f"{name} is set (ends in ...{val[-4:]})")
        else:
            show(WARN, f"{name} is empty (needed from {phase})")

    key_status("GOOGLE_PLACES_API_KEY", "Phase 2")
    key_status("REOON_API_KEY", "Phase 4")
    import csv as _csv
    for _t in _csv.DictReader(open(PROJECT_DIR / "config" / "verifiers.csv")):
        for _k in [k for k in _t["env_keys"].split(";") if k and k != "REOON_API_KEY"]:
            if not (env.get(_k) or "").strip():
                continue          # optional: only list the verifier keys you have set
            key_status(_k, "free verifier")
    for k in ["PROSPEO_API_KEY", "HUNTER_API_KEY", "TOMBA_API_KEY", "LUSHA_API_KEY",
              "ZEROBOUNCE_API_KEY", "APIFY_API_TOKEN"]:
        key_status(k, "Phase 4, optional free tier")
    key_status("GOOGLE_SHEET_ID", "Phase 5")
    key_status("GEMINI_API_KEY", "Phase 6")

    cap = (env.get("MAX_PLACES_CALLS_PER_RUN") or "").strip()
    if cap.isdigit() and int(cap) > 0:
        show(OK, f"Places API hard cap: {cap} calls per run")
    else:
        show(FAIL, "MAX_PLACES_CALLS_PER_RUN must be a positive number")

    # Keys must never appear inside the scripts
    for name in ["GOOGLE_PLACES_API_KEY", "REOON_API_KEY", "GEMINI_API_KEY", "PROSPEO_API_KEY",
                 "HUNTER_API_KEY", "TOMBA_API_KEY", "TOMBA_API_SECRET", "LUSHA_API_KEY",
                 "ZEROBOUNCE_API_KEY", "BRAVE_API_KEY", "APIFY_API_TOKEN"]:
        val = (env.get(name) or "").strip()
        if len(val) > 8:
            for f in (PROJECT_DIR / "scripts").glob("*.py"):
                if val in f.read_text():
                    show(FAIL, f"{name} value found inside {f.name} — remove it, keys belong in .env only")

# 4. Folders
for folder in ["config", "scripts", "data", "cache", "logs", "secrets"]:
    if (PROJECT_DIR / folder).is_dir():
        show(OK, f"folder {folder}/ exists")
    else:
        show(FAIL, f"folder {folder}/ missing")

print()
print("All good!" if problems == 0 else f"{problems} problem(s) to fix (marked [!!]).")
print("[--] items are fine for now; they're needed in later phases.\n")
sys.exit(1 if problems else 0)
