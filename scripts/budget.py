"""
Safety cap for paid API calls.

Every script that calls a paid API creates a CallBudget and calls
budget.spend() right BEFORE each real (non-cached) request. When the cap is hit,
BudgetReached is raised, the script saves its progress and stops cleanly.
Running it again later continues where it left off.

Each run's call count and estimated cost is appended to logs/costs.csv.
"""

import csv
import os
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_DIR / ".env")


class BudgetReached(Exception):
    """Raised when a script has used up its allowed paid calls for this run."""


class CallBudget:
    def __init__(self, service: str, cap_setting: str, default_cap: int, usd_per_call: float):
        """
        service      – a label for the log, e.g. "places_text_search"
        cap_setting  – the .env setting that holds the cap, e.g. "MAX_PLACES_CALLS_PER_RUN"
        default_cap  – used only if the .env setting is missing
        usd_per_call – ESTIMATED list price per call (before any free allowance)
        """
        self.service = service
        self.max_calls = int(os.getenv(cap_setting, default_cap))
        self.usd_per_call = usd_per_call
        self.used = 0
        self.started = datetime.now().isoformat(timespec="seconds")

    def spend(self):
        """Call this right before every paid request."""
        if self.used >= self.max_calls:
            raise BudgetReached(
                f"Reached the cap of {self.max_calls} {self.service} calls for this run. "
                f"Progress is saved — run the script again to continue."
            )
        self.used += 1

    @property
    def estimated_cost(self) -> float:
        return round(self.used * self.usd_per_call, 2)

    def summary(self) -> str:
        return (f"{self.service}: {self.used}/{self.max_calls} paid calls this run, "
                f"estimated list-price cost ${self.estimated_cost:.2f} "
                f"(before any Google free monthly allowance)")

    def write_log(self):
        """Append this run's usage to logs/costs.csv."""
        log_file = PROJECT_DIR / "logs" / "costs.csv"
        log_file.parent.mkdir(exist_ok=True)
        is_new = not log_file.exists()
        with open(log_file, "a", newline="") as f:
            w = csv.writer(f)
            if is_new:
                w.writerow(["run_started", "run_finished", "service", "calls", "cap",
                            "usd_per_call", "estimated_usd"])
            w.writerow([self.started, datetime.now().isoformat(timespec="seconds"),
                        self.service, self.used, self.max_calls, self.usd_per_call,
                        self.estimated_cost])


# ---------- Google Cloud free-trial guard (owner decision 2026-11-18) ----------
# The owner is on Google's free trial (credit shown as ₹28,569, card not charged unless
# they upgrade). Places spend is spread so the credit lasts at least 60 days and stops
# well before it runs out. Spend is estimated at LIST price and Google's free monthly
# allowance is ignored, so the real spend is lower than what we count (safety margin).
# Every paid call is already written to logs/places_calls.log ("PAID"); that file is the
# source of truth for what has been spent.

import math  # noqa: E402

PLACES_CALL_LOG = PROJECT_DIR / "logs" / "places_calls.log"
GOOGLE_SPEND_LOG = PROJECT_DIR / "logs" / "google_spend.csv"


class GoogleTrial:
    def __init__(self, usd_per_call):
        self.credit_inr = float(os.getenv("GOOGLE_TRIAL_CREDIT_INR") or 28569)
        self.min_days = int(os.getenv("GOOGLE_TRIAL_MIN_DAYS") or 60)
        # ₹28,569 is Google's standard $300 trial → ₹95.23 per $
        self.inr_per_usd = float(os.getenv("INR_PER_USD") or 95.23)
        self.stop_share = float(os.getenv("GOOGLE_TRIAL_STOP_AT") or 0.90)
        self.inr_per_call = usd_per_call * self.inr_per_usd
        # spread the usable part (up to the hard stop) over at least min_days
        self.daily_calls = math.floor(self.credit_inr * self.stop_share / self.min_days
                                      / self.inr_per_call)
        self.total_calls = math.floor(self.credit_inr * self.stop_share / self.inr_per_call)
        self.calls_all, self.calls_today = self._count()

    def _count(self):
        today = datetime.now().date().isoformat()
        total = day = 0
        if PLACES_CALL_LOG.exists():
            for line in PLACES_CALL_LOG.read_text().splitlines():
                bits = line.split("\t")
                if len(bits) > 1 and bits[1] == "PAID":
                    total += 1
                    day += bits[0].startswith(today)
        return total, day

    def allowed_now(self):
        return max(0, min(self.daily_calls - self.calls_today,
                          self.total_calls - self.calls_all))

    def status(self, extra_calls=0):
        spent = (self.calls_all + extra_calls) * self.inr_per_call
        pace = self.daily_calls * self.inr_per_call
        left = self.credit_inr * self.stop_share - spent
        return (f"Google trial: ≈₹{spent:,.0f} of ₹{self.credit_inr:,.0f} used "
                f"({spent / self.credit_inr:.0%}), counted at list price. Daily cap "
                f"{self.daily_calls} calls ≈ ₹{pace:,.0f}/day → at full pace it lasts "
                f"{left / pace:.0f} more days, then stops at {self.stop_share:.0%} used "
                f"(never into real charges).")

    def write_log(self, calls_this_run):
        GOOGLE_SPEND_LOG.parent.mkdir(exist_ok=True)
        new = not GOOGLE_SPEND_LOG.exists()
        total = self.calls_all + calls_this_run
        with open(GOOGLE_SPEND_LOG, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["run_finished", "calls_this_run", "inr_this_run",
                            "calls_total", "inr_total", "share_of_credit", "daily_cap"])
            w.writerow([datetime.now().isoformat(timespec="seconds"), calls_this_run,
                        round(calls_this_run * self.inr_per_call, 2), total,
                        round(total * self.inr_per_call, 2),
                        round(total * self.inr_per_call / self.credit_inr, 4),
                        self.daily_calls])
