"""
Phase 6a — AI visibility check with the FREE Gemini API (the only AI API allowed, rule 1).

    python scripts/ai_visibility.py            # all cities in config/cities.csv
    python scripts/ai_visibility.py --dry-run  # show the questions; no calls
    python scripts/ai_visibility.py --refresh  # re-ask today (before sending "today" emails)

For each city it asks the questions in config/ai_questions.txt, each TWICE (answers vary),
without Google Search grounding (not in the free tier — so answers reflect Gemini's own
knowledge, not a live search). Answers are cached per city in data/ai_visibility/<city>.json — a city
is asked once; re-runs are free. Stops cleanly at the free tier's limit (HTTP 429).

Per clinic it records in data/discovered.csv:
  ai_visibility   e.g. "Gemini: named in 2 of 6 answers (Nov 17)" or "Gemini: not named in 6 answers (Nov 17)"
  ai_competitors  clinics Gemini named in that city, most-named first (max 3, never itself)
Only Gemini is tested, so emails must say "Gemini", never "AI search" in general.
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path

import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
from find_emails import read_rows, write_rows  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_DIR / ".env")
CONFIG = PROJECT_DIR / "config"
OUT_DIR = PROJECT_DIR / "data" / "ai_visibility"
API = "https://generativelanguage.googleapis.com/v1beta"
REPEATS = 2
SECONDS_BETWEEN_CALLS = 7          # free tier allows ~10 requests/minute
GENERIC_WORDS = {"med", "spa", "medspa", "medical", "aesthetics", "aesthetic", "clinic",
                 "skin", "and", "the", "of", "at", "by", "center", "wellness", "beauty",
                 "llc", "inc", "studio", "lounge", "institute", "dermatology", "laser",
                 "co", "company", "group", "plastic", "surgery", "health"}


class FreeTierLimit(Exception):
    pass


def norm(s):
    s = re.sub(r"[’'`]", "", (s or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def core_tokens(name, city_words):
    """Distinctive words of a clinic name ('Austin Med Spa' → {'austin'} is too weak)."""
    name = re.split(r"\s[-|•:]\s|\s\|\s", name)[0]
    toks = [t for t in norm(name).split() if t not in GENERIC_WORDS and t not in city_words]
    return [t for t in toks if len(t) >= 3]


def mentioned(row, answer_norm, city_words):
    toks = core_tokens(row["business_name"], city_words)
    if toks and all(re.search(rf"\b{re.escape(t)}\b", answer_norm) for t in toks):
        return True
    root = norm((row.get("domain") or "").split(".")[0]).replace(" ", "")
    flat = answer_norm.replace(" ", "")
    if len(root) >= 6 and root in flat:
        return True
    # names made only of generic words (e.g. "Austin Med Spa"): require the exact name
    if not toks:
        full = norm(re.split(r"\s[-|•:]\s", row["business_name"])[0])
        return len(full.split()) >= 2 and re.search(rf"\b{re.escape(full)}\b", answer_norm)
    return False


LABEL_WORDS = (r"\b(tip|note|factor|consider|cost|price|look for|why|how|what|best|top|"
               r"treatment|botox|filler|questions?|reviews?|locations?|services?|known|vibe|"
               r"credentials|consultation|summary|key|ask|experience|assistant|practitioner|"
               r"nurse|injector|for|overview|bottom line|verdict|pro|cons?|budget|option)\b")


def named_in(answer):
    """Clinic names Gemini put forward: bold text that is a list item or heading, never a
    label like '**Vibe:**' or '**Best For:**'."""
    names = []
    for m in re.finditer(r"\*\*([^*\n]{3,70})\*\*(.?)", answer):
        text, after = m.group(1).strip(), m.group(2)
        if text.endswith(":") or after == ":":
            continue                                    # a label, not a name
        names.append(text)
    out = []
    for n in names:
        n = re.sub(r"\s*\(.*?\)\s*", " ", n).strip(" :.-–—")
        n = re.sub(r"^\d+\.\s*", "", n)
        if (3 <= len(n) <= 60 and n[0].isupper() and not re.search(LABEL_WORDS, n, re.I)
                and not re.search(r"\b(board-certified|or|vs\.?)\b", n, re.I)
                and not re.search(r"\b(all[eē]|allergan|brilliant distinctions|xeomin|jeuveau|"
                                  r"juveau|dysport|daxxify|juvederm|restylane|botox cosmetic)\b",
                                  n, re.I)):
            out.append(n)
    return list(dict.fromkeys(out))


def merge_key(name):
    """'Restora Austin Plastic Surgery Centre' and 'Restora … & MedSpa' → same clinic."""
    toks = [t for t in norm(name).split() if t not in GENERIC_WORDS]
    return " ".join(toks[:2]) or norm(name)


# ---------- Gemini ----------

class Gemini:
    def __init__(self, key):
        self.h = {"x-goog-api-key": key, "Content-Type": "application/json"}
        self.models = ([os.getenv("GEMINI_MODEL").strip()] if os.getenv("GEMINI_MODEL", "").strip()
                       else self.pick_models())
        self.model = self.models[0]
        # Google Search grounding is NOT in the free tier (tested 2026-11-17: 429 at once),
        # so answers come from Gemini itself. Set GEMINI_GROUNDING=1 only on a paid plan.
        self.grounding = os.getenv("GEMINI_GROUNDING", "").strip() == "1"
        self.last = 0.0

    def pick_models(self):
        r = requests.get(f"{API}/models", headers=self.h, params={"pageSize": 200}, timeout=30)
        if r.status_code in (400, 401, 403):
            sys.exit("Gemini key refused — check GEMINI_API_KEY in .env.")
        names = [m["name"].split("/")[1] for m in r.json().get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
        flash = [n for n in names if "flash" in n and not any(
            x in n for x in ("lite", "image", "tts", "audio", "live", "thinking", "exp", "preview"))]
        if not flash:
            flash = [n for n in names if "flash" in n]
        if not flash:
            sys.exit("No Gemini Flash model available to this key.")

        def ver(n):
            m = re.search(r"(\d+(?:\.\d+)?)", n)
            return float(m.group(1)) if m else 0
        return sorted(flash, key=lambda n: (ver(n), "latest" not in n), reverse=True)[:4]

    def ask(self, question, _tries=0):
        wait = SECONDS_BETWEEN_CALLS - (time.time() - self.last)
        if wait > 0:
            time.sleep(wait)
        body = {"contents": [{"parts": [{"text": question}]}]}
        if self.grounding:
            body["tools"] = [{"google_search": {}}]
        try:
            r = requests.post(f"{API}/models/{self.model}:generateContent", headers=self.h,
                              json=body, timeout=150)
        except requests.RequestException:
            r = None
        self.last = time.time()
        code = r.status_code if r is not None else 503
        if code in (400, 429) and self.grounding:
            self.grounding = False                 # search mode not allowed → plain answers
            return self.ask(question, _tries)
        if code == 429:
            raise FreeTierLimit("Gemini free-tier limit reached — progress saved; run again later")
        if code in (500, 503, 504) or r is None:   # busy: wait, then try the next model
            if _tries < 2:
                time.sleep(30)
                return self.ask(question, _tries + 1)
            i = self.models.index(self.model)
            if i + 1 < len(self.models):
                self.model = self.models[i + 1]
                print(f"  ({self.models[i]} is busy — switching to {self.model})")
                return self.ask(question, 0)
            raise FreeTierLimit("Gemini is busy right now — progress saved; run again later")
        if code == 404 and self.model != self.models[-1]:
            self.model = self.models[self.models.index(self.model) + 1]
            return self.ask(question, 0)
        if code != 200:
            msg = (r.json().get("error") or {}).get("message", "") if r.content else ""
            raise FreeTierLimit(f"Gemini error {code}: {msg[:150]}")
        cand = (r.json().get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []))
        return text, self.grounding


# ---------- main ----------

def city_rows(rows, city, state):
    return [r for r in rows if r.get("state") == state]


def main():
    ap = argparse.ArgumentParser(description="Gemini AI-visibility check per city (free tier).")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--refresh", action="store_true",
                    help="ask again today (free); old answers are kept as an archive file")
    args = ap.parse_args()

    with open(CONFIG / "cities.csv", newline="") as f:
        cities = [(r["city"].strip(), r["state"].strip()) for r in csv.DictReader(f)]
    questions = [q.strip() for q in (CONFIG / "ai_questions.txt").read_text().splitlines()
                 if q.strip() and not q.startswith("#")]
    if args.dry_run:
        for c, s in cities:
            for q in questions:
                print(f"  {q.replace('[city]', f'{c}, {s}')}  ×{REPEATS}")
        print(f"\n{len(cities) * len(questions) * REPEATS} Gemini calls (free tier), cached per city.\n")
        return

    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        sys.exit("GEMINI_API_KEY is empty in .env — add it first.")
    gem = Gemini(key)
    print(f"\nUsing {gem.model} (free tier; fallbacks: {', '.join(gem.models[1:]) or 'none'}).\n")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rows, stopped = read_rows(), None

    for city, state in cities:
        f = OUT_DIR / f"{norm(city).replace(' ', '_')}_{state.lower()}.json"
        data = json.loads(f.read_text()) if f.exists() else {"city": city, "state": state,
                                                               "answers": []}
        if args.refresh and data["answers"] and any(
                a["asked_on"] != date.today().isoformat() for a in data["answers"]):
            old = data["answers"][-1]["asked_on"]
            f.with_name(f.stem + f"_{old}.json").write_text(json.dumps(data, indent=1))
            data = {"city": city, "state": state, "answers": []}
        done = {(a["question"], a["repeat"]) for a in data["answers"]}
        try:
            for q in questions:
                qq = q.replace("[city]", f"{city}, {state}")
                for n in range(1, REPEATS + 1):
                    if (qq, n) in done:
                        continue
                    text, grounded = gem.ask(qq)
                    data["answers"].append({"question": qq, "repeat": n, "model": gem.model,
                                            "grounded": grounded, "asked_on": date.today().isoformat(),
                                            "answer": text})
                    f.write_text(json.dumps(data, indent=1))
                    print(f"  {qq[:60]:60} #{n} {'(with Google Search)' if grounded else ''}")
        except (FreeTierLimit, requests.RequestException) as e:
            stopped = str(e)

        # ---- score every clinic in this city's state ----
        answers = data["answers"]
        if not answers:
            continue
        state_name = {"TX": "texas", "FL": "florida", "AZ": "arizona", "CA": "california",
                      "NY": "new york", "GA": "georgia", "NV": "nevada", "CO": "colorado"}
        city_words = (set(norm(city).split()) | {state.lower()}
                      | set(state_name.get(state, "").split()))
        crs = city_rows(rows, city, state)
        named, label = Counter(), {}
        for a in answers:
            for n in dict.fromkeys(merge_key(x) for x in named_in(a["answer"])):
                named[n] += 1
            for x in named_in(a["answer"]):
                label.setdefault(merge_key(x), x)     # first spelling Gemini used
        named = Counter({label[k]: v for k, v in named.items()})
        when = date.fromisoformat(answers[-1]["asked_on"]).strftime("%b %-d")
        for r in crs:
            hits = sum(1 for a in answers if mentioned(r, norm(a["answer"]), city_words))
            r["ai_visibility"] = (f"Gemini: named in {hits} of {len(answers)} answers ({when})"
                                  if hits else f"Gemini: not named in {len(answers)} answers ({when})")
            own = set(core_tokens(r["business_name"], city_words))
            comps = [n for n, _ in named.most_common()
                     if not (own and own <= set(norm(n).split()))][:3]
            r["ai_competitors"] = "; ".join(comps)
        data["named_counts"] = named.most_common(20)
        f.write_text(json.dumps(data, indent=1))
        ours = sum(1 for r in crs if r["ai_visibility"].startswith("Gemini: named"))
        print(f"{city}: {len(answers)} answers, {ours} of our {len(crs)} clinics named. "
              f"Most named: {', '.join(n for n, _ in named.most_common(5))}\n")
        if stopped:
            break

    write_rows(rows)
    if stopped:
        print(f"Stopped: {stopped}")
    print("Saved: data/ai_visibility/*.json and columns ai_visibility / ai_competitors.\n")


if __name__ == "__main__":
    main()
