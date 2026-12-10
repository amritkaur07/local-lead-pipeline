"""
Keeps the two nightly tasks from writing data/discovered.csv at the same time.

    python scripts/pipeline_lock.py start   # discovery task, first step
    python scripts/pipeline_lock.py end     # discovery task, last step
    python scripts/pipeline_lock.py wait    # email task, first step

"wait" returns as soon as discovery is not running. It also covers catch-up days (Mac was
off, both tasks start together on wake): if discovery hasn't finished today yet and it's
past its start time, it gives discovery up to 20 minutes to begin before carrying on.
A lock older than 6 hours is treated as left over from a crashed run and ignored.
Gives up after 4 hours of waiting so the email task never hangs forever.
"""

import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
LOCK = PROJECT_DIR / "data" / ".discovery_running"
DONE = PROJECT_DIR / "data" / ".discovery_last_done"
DISCOVERY_STARTS = (21, 30)          # 9:30 PM local time
STALE = timedelta(hours=6)


def running():
    if not LOCK.exists():
        return False
    age = datetime.now() - datetime.fromtimestamp(LOCK.stat().st_mtime)
    return age < STALE


def done_today():
    return DONE.exists() and DONE.read_text().strip() == datetime.now().date().isoformat()


def main(cmd):
    LOCK.parent.mkdir(exist_ok=True)
    if cmd == "start":
        LOCK.write_text(datetime.now().isoformat(timespec="seconds"))
        print("Discovery marked as running.")
    elif cmd == "end":
        LOCK.unlink(missing_ok=True)
        DONE.write_text(datetime.now().date().isoformat())
        print("Discovery marked as finished.")
    elif cmd == "wait":
        start = time.time()
        now = datetime.now()
        past_start = (now.hour, now.minute) >= DISCOVERY_STARTS
        if past_start and not done_today() and not running():
            print("Discovery hasn't run yet today — giving it up to 20 minutes to start…")
            while time.time() - start < 20 * 60 and not running() and not done_today():
                time.sleep(30)
        waited = False
        while running() and time.time() - start < 4 * 3600:
            if not waited:
                print("Discovery is still running — waiting for it to finish…")
                waited = True
            time.sleep(60)
        if running():
            print("Waited 4 hours; carrying on anyway.")
        mins = int((time.time() - start) / 60)
        print(f"Go: discovery is not running (waited {mins} min).")
    else:
        sys.exit("Use: start | end | wait")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "")
