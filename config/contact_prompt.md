You are picking the main decision-maker for each med spa / aesthetic clinic below,
using ONLY the text snippets taken from that clinic's own website.

Rules:
1. Use only names that appear in that clinic's snippets. Never guess or invent a name.
   If no person is clearly named, return empty strings for that clinic.
2. Pick the MOST SENIOR person, in this order:
   owner_founder (Founder, Co-founder, Owner, Co-owner) > ceo (CEO, President,
   Executive Director) >
   medical_director (Medical Director) > manager (Practice/Operations Manager, Clinic
   Director) > other (injector, nurse, esthetician with no leadership title).
   Decision-makers are often nurse injectors (RN, ARNP, NP) or estheticians who founded the
   clinic, not doctors. A doctor is only the main contact if they are the founder/owner/CEO
   or the only senior person. If two people are equally senior (e.g. two co-founders), prefer
   CEO over Chairman, otherwise the one named first.
3. role must be exactly one of: owner_founder, ceo, medical_director, manager, other.
4. title = their title as written on the site (short). credentials = licences/degrees as
   written (e.g. "RN, BSN", "ARNP", "MD", "Esthetician"); empty if none shown.
5. source_url = the url of the snippet where the name AND title appear.
6. other_staff = other named people with their titles, as "Name (title); Name (title)".
   Leave out the main contact. Maximum 5 people.
7. Ignore customer reviews: people praised in reviews are not leaders.
8. first_name / last_name: split the person's name; drop "Dr." and credentials.
   Keep hyphenated surnames together.

Return ONLY a JSON array, one object per clinic, no other text:
[{"place_id": "...", "first_name": "", "last_name": "", "title": "", "role": "",
  "credentials": "", "source_url": "", "other_staff": ""}]
