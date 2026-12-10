# Local Lead Pipeline

**Build a verified, outreach-ready list of local businesses for any niche in any city, using official APIs and free tiers.**

Lead databases are priced for funded sales teams and are full of stale contacts. Freelancers and small agencies end up writing fragile scrapers or buying lists that bounce. This project is the pipeline I built and use instead: it finds businesses, works out who the decision-maker is, finds their email the cheapest way possible, verifies it, and hands you a clean spreadsheet.

It's written for **marketers, not engineers**. Everything is plain Python scripts, settings live in plain text and CSV files, and every step has a free `--dry-run`.

> **It never sends email.** It only builds the list. What you do with it is up to you, and you're responsible for following the outreach laws where you work (CAN-SPAM, GDPR, CASL and so on).

It ships configured for **US med spas / aesthetic clinics** as a working example. Change two config files and it works for dentists, law firms, home services or any other local niche.

---

## What it does

```
 cities.csv + search_terms.txt
            │
   1. DISCOVER ── Google Places API (official, capped, cached)
            │
   2. ENRICH ──── polite website crawler → names, emails, social links
            │      + business-name parsing, US NPI registry (free, official)
            │      + AI picks the decision-maker (in batches, no paid AI API)
            │
   3. FIND EMAIL ─ free-first waterfall: website → free finder tiers → best guess
            │
   4. VERIFY ──── stacked free verifier tiers, one check per person
            │      catch-all domains → separate list, never marked "verified"
            │
   5. (optional) AI VISIBILITY ─ does Gemini recommend this business in its city?
            │                    + fact-checked personalised first lines
            ▼
   data/discovered.csv  →  Google Sheet / outreach.csv
```

### Built-in safety

- **Hard cost caps.** Every paid call goes through `scripts/budget.py`. A run stops cleanly at the cap in `.env` and logs its cost to `logs/costs.csv`.
- **Never pays twice.** Every API response is cached on disk, and every script is resumable.
- **Free first.** Free sources are always tried before anything that spends credits, and monthly free-tier credits are tracked per tool.
- **Polite crawling.** It obeys robots.txt, waits between requests to each site, and identifies itself.
- **Strict verification.** Only a "valid" result counts. Unknown or unrecognised replies are never treated as valid.
- **Data minimisation.** It never stores phone numbers and never stores generic inboxes (info@, hello@) as contacts.
- **Deduplicated** by Google place ID and by website domain.
- **Keys stay out of git.** They live in `.env` and `secrets/`, which are both git-ignored.

---

## Quick start (about 10 minutes)

You need **Python 3.10+** ([python.org](https://www.python.org/downloads/)).

```bash
git clone https://github.com/amritkaur07/local-lead-pipeline
cd local-lead-pipeline
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # Windows: copy .env.example .env
```

Open `.env` in any text editor. To start, you only need:

| Setting | Where to get it | Cost |
|---|---|---|
| `GOOGLE_PLACES_API_KEY` | Google Cloud Console → enable Places API | Google's monthly free credit covers small runs; set a budget alert |
| `CRAWLER_CONTACT_EMAIL` | your own email (sent to websites so they know who's crawling) | free |
| one verifier key, e.g. `REOON_API_KEY` | see `config/verifiers.csv` for sign-up links | free tier |

Everything else is optional. Add finder and verifier keys as you sign up. Then check your setup:

```bash
python scripts/check_setup.py      # makes no internet calls, always free
python scripts/test_tools.py       # tests each key on its free plan, uses no credits
```

---

## Choose your niche and cities

**`config/cities.csv`**: one city per row.

```csv
city,state
Austin,TX
Denver,CO
```

**`config/search_terms.txt`**: one search per line. Each line is searched in every city.

```
dentist
cosmetic dentist
```

Before spending anything, see the plan and the worst-case cost:

```bash
python scripts/discover_places.py --dry-run
```

---

## Running the pipeline

### 1. Discover businesses

```bash
python scripts/discover_places.py --dry-run    # free: plan + worst-case cost
python scripts/discover_places.py              # real run, capped by MAX_PLACES_CALLS_PER_RUN
```
→ `data/discovered.csv`

### 2. Enrich: find the decision-maker

```bash
python scripts/crawl_websites.py --limit 50    # polite crawl, free
python scripts/names_from_business.py          # "Dr. Jane Smith Dermatology" → Jane Smith (free)
python scripts/npi_names.py                    # US healthcare only: official NPI registry (free)
python scripts/pick_contacts.py prepare        # batch of ≤50 for AI to choose the contact
```

`pick_contacts` uses AI without a paid API. Run the batch in a Claude Code session ("pick contacts for batch_001") or with the `claude` CLI (`python scripts/pick_contacts.py run batch_001`), then:

```bash
python scripts/pick_contacts.py apply batch_001
```

### 3. Find emails (free-first waterfall)

```bash
python scripts/sweep_emails.py                     # more pages on the business's own site (free)
python scripts/find_emails.py --dry-run --limit 20 # shows the plan, uses nothing
python scripts/find_emails.py --limit 20           # waterfall + ONE verification per person
```

Waterfall order: **business website → Prospeo → Hunter → Tomba → Lusha → best-guess pattern**. The order and free limits are in `config/free_tiers.csv`. Tools without a free API go on a manual list:

```bash
python scripts/manual_lookup.py export   # spreadsheet to fill in by hand from the tools' web apps
python scripts/manual_lookup.py import   # queue what you found for verification
```

Optional, and paid with a monthly cap: public Instagram/Facebook **business** profile emails via Apify.
```bash
python scripts/social_emails.py --dry-run
```

### 4. Verify

Verification runs inside `find_emails.py`, trying the free verifiers in `config/verifiers.csv` in order (daily-reset tiers first, then monthly, then one-time sign-up credits). For verifiers that only have a web app:

```bash
python scripts/manual_verify.py export --all
```

Catch-all domains (which accept any address, so nothing can be confirmed) get their own list:

```bash
python scripts/catch_all_list.py
```
See `docs/catch-all-sending.md` for why this matters for deliverability.

### 5. Optional: AI visibility and personalised first lines

```bash
python scripts/ai_visibility.py --dry-run    # questions per city, no calls
python scripts/ai_visibility.py              # Gemini free tier, cached per city
python scripts/service_evidence.py           # services each business claims, with source quote
python scripts/write_copy.py prepare         # briefs for verified leads only
python scripts/write_copy.py apply copy_001  # rejects copy with invented facts, links or hype
python scripts/write_copy.py export          # data/outreach.csv
```

Edit `config/copy_prompt.md` for your own offer, and set `SENDER_NAME` in `.env`. The checker only allows claims that are backed by saved data.

---

## Project layout

```
config/    your settings: cities, searches, tool order, free limits, prompts
scripts/   one script per step
docs/      notes on email finding and catch-all sending
data/      outputs (git-ignored)
cache/     saved API responses so re-runs are free (git-ignored)
logs/      run and cost logs (git-ignored)
secrets/   Google service-account file for Sheets (git-ignored)
```

## Adapting to a new niche

1. Edit `config/search_terms.txt` and `config/cities.csv`.
2. Update `config/known_chains.txt` with big chains you want flagged.
3. Edit `config/contact_prompt.md` to say who the decision-maker is in your niche (owner, managing partner, practice manager…).
4. If you use step 5, edit `config/ai_questions.txt` and `config/copy_prompt.md`.
5. `npi_names.py` only helps for US healthcare. Skip it for other niches.

## Roadmap

- Ready-made niche presets (dental, legal, home services)
- One-command run for a new batch of cities
- Automated tests
- More free verifier and finder integrations

Issues and pull requests are welcome, especially from fellow marketers. If something in the setup confused you, that's a bug in the docs.

## Responsible use

Only contact businesses about things relevant to them, honour opt-outs, include a valid postal address and unsubscribe option in emails, and follow the laws in your market and theirs. The pipeline is built to collect business contact data only, and as little of it as possible.

## License

MIT, see [LICENSE](LICENSE).
