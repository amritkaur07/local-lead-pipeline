# Finding personal emails — options (decide before Phase 4)

**Goal:** a personal email for the main decision-maker, verified, with zero bounces.
Generic emails (see `config/generic_email_prefixes.txt`) are never stored.
Catch-all, risky or unknown emails are never marked `ready_to_send = YES`.

> Prices are approximate from memory and change often. Check the current price
> on the provider's own site before paying anything.

## How it works (every option)

1. **Phase 3 crawler (free):** finds the founder/owner name and the website domain.
   It also picks up any personal email shown on the site.
2. **Make guesses (free):** for "Jane Smith" at exampleclinic.com, try in this order:
   `jane@` → `jane.smith@` → `jsmith@` → `janesmith@` → `smith@`.
3. **Verify (paid, cheap):** check the guesses one at a time and **stop at the first "valid"**.
   First test one made-up address (e.g. `xq7test@domain`). If the domain accepts
   *anything* (catch-all), stop: it can't be verified safely, so the row is marked NO.

## Options

| Option | What it is | Free tier | Paid cost (approx.) | Verdict |
|---|---|---|---|---|
| A. DIY free check | Our script asks the mail server directly | Free | $0 | **Not recommended.** Home internet usually blocks this, it can get your IP blacklisted, and it can't handle catch-alls. |
| B. Guess + verifier | Our guesses, checked by a verification service | ZeroBounce ~100/month; others give small trial credits | MillionVerifier ~$37 per 10,000 checks; ZeroBounce / NeverBounce / Bouncer ~$0.007–0.01 per check | **Recommended.** Cheapest, and we control the rules. |
| C. Email-finder tool | Service guesses + verifies for you from name + domain | Hunter ~25 finds/month; Snov.io ~50 credits/month | Hunter from ~$49/month; Snov.io from ~$39/month | Good top-up for names B can't solve. Monthly fee. |
| D. Contact databases | Apollo, RocketReach and similar | Limited | $50–100+/month | **Avoid.** Built largely from LinkedIn data and often include generic or outdated emails. |

## Rough cost for 1,000 clinics with option B

- About 700 clinics with a founder name found (estimate)
- About 2 checks each before a hit or a stop ≈ 1,400 checks
- MillionVerifier: ~**$5–10** · ZeroBounce: ~**$12–15**

## What to expect

Small clinics often use Gmail addresses or catch-all domains, which we can't verify safely.
Expect roughly **a third to a half** of named contacts to end up with a verified
personal email (estimate; we'll measure on the first 50).

## Suggested plan

Start with **B** on 50 clinics using free credits. Measure the hit rate, then decide
whether adding **C** (Hunter free tier first) for the leftovers is worth it.

---

# Phase 4 plan (2026-11-16)

## What we're working with (free DNS check)

167 clinics have a named contact on their own domain (160 with a full name).

| Email system | Clinics | What it means |
|---|---|---|
| Google Workspace | 77 | Usually verifiable → best chance of a clean "valid" |
| Microsoft 365 | 35 | Often answers "unknown" → many will end up NO |
| Other hosts | 33 | Mixed; some are catch-all |
| GoDaddy / security gateways | 5 | Mixed |
| No mail server at all | 17 | Can't receive email at that domain → skipped, costs nothing |

## Steps for each contact (`scripts/find_emails.py`, to be built)

1. **Free:** skip domains with no mail server.
2. **1 check — catch-all test:** verify a made-up address (e.g. `zq7x41@domain`). If the
   server says it exists, the domain accepts everything → mark `catch_all`, ready = NO, stop.
3. **Up to 5 checks — guesses**, stopping at the first `valid`. If staff emails on the site
   show the format (e.g. `anita@`), that format goes first. Otherwise:
   `first@` → `first.last@` → `flast@` → `firstlast@` → `last@`.
4. The 8 emails already found on websites are verified directly (1 check each).
5. `ready_to_send = YES` only for `valid`. Catch-all, unknown, risky, invalid → NO.
6. Every answer is cached (never paid twice) and each run is capped by
   `MAX_VERIFY_CALLS_PER_RUN` in `.env`.

## Expected size and cost

About 150 contacts × (1 catch-all test + ~2–3 guesses on average) ≈ **450–600 checks**.
Worst case: ~900.

Prices from late-2026 review sites. **Confirm on the vendor's own page before paying.**

| Service | Free | Smallest useful purchase | This list |
|---|---|---|---|
| **MillionVerifier** (recommended) | ~100 credits at signup (some sources: 500 with a business email) | ~$39 for 10,000; credits don't expire | ~$2–4 worth of credits; the $39 pack covers ~15 more batches of cities |
| ZeroBounce | 100 credits **every month** | ~$39 for 2,000 | covers this list once |
| Reoon | 100 credits + ~20/day | ~$12 for 10,000 | cheapest, less proven |

## Test before buying

Run the first ~15–20 clinics on free signup credits. Look at the hit rate and spot-check
results. Only then decide whether to buy a pack.

**Decision (2026-11-17):** Reoon Email Verifier — free ~600 checks/month, then ~$12 per
10,000. Only Reoon `valid` counts; catch-all, unknown, risky, role-based and disposable
are never marked ready to send.
