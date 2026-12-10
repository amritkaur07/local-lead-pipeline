# Sending to the catch-all list

**What it is.** Some clinics' email servers accept mail for *any* address. Nobody can
check whether `jane@clinic.com` really exists there, so those leads are kept apart from
the verified ones:

| List | Column values | Meaning |
|---|---|---|
| Verified | `send_list = verified`, `ready_to_send = YES` | A verifier said the address is valid |
| Catch-all | `send_list = catch_all`, `ready_to_send = NO` | Best guess on a domain that accepts any address |

The catch-all list is in `data/catch_all_leads.csv` (independent clinics first).

**Rules for the sender (owner decision 2026-11-18).** This project never sends anything;
whoever sends must:

1. Send the catch-all list from **one sending domain only**, never the domain used for the
   verified list. A spare domain protects your main one if bounces climb.
2. Send in **small batches** (for example 20–30 a day per mailbox), not all at once.
3. **Pause automatically if bounces go above 2%** of what has been sent, and look at what
   bounced before sending more.
4. A bounced address is wrong: mark it in `owner_notes` and don't send it again.

**Why the 2% limit.** Mail providers start sending you to spam when bounces are high.
Expect catch-all guesses to bounce more than verified ones. Most of these guesses use the
`first@` format, which matched 15 of the first 16 verified emails, but that's not proof
for any one clinic.
