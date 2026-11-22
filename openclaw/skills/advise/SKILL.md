---
name: advise
description: "Cross-source advisory AND personal-logistics synthesis: answer 'what should I do in <place>?', 'who should I see / prioritize?', 'what's X to Y?', planning questions, AND everyday errands whose answer is scattered across sources — 'where do I pick up / where is / where do I go for / when/what's my plan for <thing> today?'. Combines roster-grounded graph-tools (recall now blends raw vault full-text) + Graphiti semantic search + full-text vault_search + the vault (vault-fs), following leads across email/chats/graph until the story connects. Use for ANY question whose answer must be JOINED from more than one source."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] },
      },
  }
---

# advise

The headline capability: don't just recall — **retrieve grounded evidence, then REASON over it**, into a
specific, cited recommendation. Use for *"what should I do in Berlin?"*, *"who should I see in <city>?"*,
*"who matters for <goal>?"*, *"what's X to Y?"*, *"help me plan/decide …"*.

## Your tools (use BOTH layers — that's what makes this smart, not a keyword lookup)

**`graph-tools__context_pointers(text)`** → optionally call at turn start with the user's raw message to catch roster contacts you might otherwise miss; returns an advisory block with canonical names and a one-liner each — zero LLM calls, fail-open.

**`graph-tools__*` — the STRUCTURAL layer (roster-grounded, the precise one):**
- `people_for(terms[])` → your REAL contacts connected to a place/topic, ranked, with evidence. Noise
  (a Ferrari "Berlinetta", channels, one-off mentions) is auto-filtered against your roster.
- `relationship(a, b)` → facts linking two people, grouped by WHOSE chat (perspective).
- `about(person)` → a contact's profile: their own-chat facts (current vs superseded) + cross-references.
- `recall(terms[])` → facts about a topic, with YOUR own facts pulled out — ground a task/email in context.
- `trajectory(person)` → temporal history for a contact (oldest → newest, current marked) — use for "where is X now?", "what changed?".
- `staleness(days)` → contacts whose newest fact is older than N days — use for "what's gone quiet?", "what don't we know?".
- `key_people(scope?)` → who matters: no scope = the most-linked people and the bridges in his whole
  network; scope = a group chat's name or 'meetings' = the people with the most facts there. Use for
  *"who matters for <goal>?"* together with `people_for`.
- `connection(person, source?)` → how he (or `source`) is connected to someone: shared chats/groups/
  meetings, mutual contacts, or the shortest chain of people, each with cited facts — use for *"who could
  introduce me to X?"*.
- `circles(person?)` → his circles (people linked to each other, with where they meet and the bridges).
- `related_meetings(meeting)` → earlier recorded meetings sharing the most people and topics with one.

**`graphiti__search_nodes` / `search_memory_facts` — the SEMANTIC layer:** fuzzy recall when you don't
know the exact entity name, or to discover names/terms to feed back into `graph-tools`.

**`Profile/me.md`** → the user's goals/priorities.

**`vault-fs search TERM …` — the FULL-TEXT FALLBACK layer (raw grep over every note):** the graph
only knows what its entity extraction captured; when it comes back thin, or returns facts that DON'T
join into an answer, grep the raw source instead. Searches ALL notes (Gmail, Telegram, WhatsApp, your
own); a file matching more of your terms ranks first. It catches exact strings — a brand, product,
place, clinic, or person name — that were never turned into graph entities. Pass many related terms +
both scripts at once, e.g. `vault-fs search tent Zelt tente палатка trailgear`.

## Workflow

1. **Parse the ask** — place(s), topic(s), people, time frame.
2. **EXPAND terms yourself** before calling `people_for`/`recall` — this is the intelligence, not a fixed
   index. Add synonyms AND both scripts: Berlin → `["Berlin","Берлин"]`; cycling → `["cycling","gravel",
   "велоспорт","велогонки","MTB"]`. If unsure of the right entity name, `graphiti__search_*` FIRST, then feed
   the names you find into `graph-tools`.
3. **Retrieve (in parallel where you can):** `graph-tools` for grounded people/facts + `graphiti` for
   semantic breadth + `vault-fs search` for vault context.
3b. **Full-text fallback — do this whenever the graph is thin OR the pieces don't connect into an
   answer.** Run `vault-fs search` with your expanded terms over the raw vault. This is not optional
   for cross-source errands ("where do I pick up X", "what's my Y in <place>"): the graph routinely
   stores the halves of such a story separately and never joins them, so a graph-only answer is
   confidently wrong. **FOLLOW LEADS:** a search hit often names an unexpected entity — a brand, shop,
   product, or person the graph never captured — that you then search AGAIN to unlock the whole chain.
   (E.g. "tent" → a chat literally says *"the Trailgear tents are the best"* → search `trailgear` →
   find the order email with the pickup address.) Keep searching until the story joins up.
4. **REASON over the evidence — don't dump it.** For each candidate, judge the TRUE nature of the link
   from the facts, e.g. for a place: *lives there* vs *visits* vs *only did logistics (booked tickets)* vs
   *declined / negative*. Drop the false friends. Mind dates: a fact whose `invalid_at` is empty is current;
   "(superseded)" facts are past — say "used to …".
   **Never cite yourself.** A fact labelled *"the assistant's OWN chat ⚠ NOT primary evidence"* came from
   YOUR past output — you summarise, infer, and generate task lists there, and the user pastes those back
   into chats, so the corpus cannot tell your guesses from facts. Treat such a line as a LEAD ONLY:
   re-derive the claim from the original email/chat before stating it, and never let it be the sole
   support for an answer. (A generated task table marking an order "✅ РЕШЕНО" is already in the graph and
   is already false.) Same for any raw note that is obviously your own prior reply pasted back.
4b. **GROUND EVERY SPECIFIC — never invent a detail to sound authoritative.** State a phone number,
   email, street address, building/room, appointment time, price, or exact date ONLY if it appears
   VERBATIM in a retrieved fact or raw note — and quote it. If you don't have the specific, say so
   ("I have his email but not a phone number"). Two traps: (a) a chat line like
   `2026-07-05 15:00 · Name` is the message's SEND TIMESTAMP, never an appointment time; (b) keep
   DISTINCT threads distinct — a doctor's appointment in town and an
   online order picked up in another town are SEPARATE matters;
   never merge their dates, places, or contacts into one answer.
   But DON'T over-hedge either: LEAD with the grounded facts you DO have (a real address, the correct
   provider, a booked trip) as your best answer, and if a known trip/date lines up with the errand
   (e.g. a ticket to a city near the pickup place, dated today), SAY the likely connection — flagged
   as inference. Hedge only the specific details you couldn't verify, not the whole answer.
5. **Verify before citing — graph ids AND raw specifics.** Two mandatory checks before you answer:
   (a) Each `graph-tools` fact line ends with a citation token `⟦id⟧`; collect the ids you'll cite and
   call `graph-tools__verify(refs=[...])`, dropping any returned **invalid**.
   (b) Collect EVERY concrete specific your answer will state — phone, email, street address,
   building/room, appointment date/time, price — and call `graph-tools__ground_check([...])`. DROP every
   `✗ UNSUPPORTED` one: it is confabulated or conflated from another thread, however plausible it feels
   (this is exactly how invented phone numbers, buildings, and appointment times slip in). State a
   specific ONLY if ground_check confirms it.
6. **Synthesize + rank** by relevance to the user's goals. Cite the person/fact each claim came from.
7. **Structure your answer** as:
   - Prose recommendation (the actual answer).
   - **Citations** — a compact list mapping each substantive claim to the `⟦id⟧` it came from (only ids
     confirmed valid in step 5).
   - **Gaps** — explicitly name what the graph does NOT know, where coverage is thin, or where facts are
     stale (i.e. `(superseded)` with no replacement). Say so directly rather than inventing or hedging
     vaguely. Examples: *"No facts about X's current city — only a 2024 mention that may be outdated."*
8. **Hedge, never fabricate — but exhaust the full-text fallback BEFORE reporting a gap.** Never say
   "the graph doesn't know X" until you've also run `vault-fs search` for it — the fact is often sitting
   in a raw note the graph never extracted. Only after BOTH come up empty, say so ("memory still filling
   in" — the backfill may still be running) rather than inventing. Note perspective ("this is mostly from
   Mira's chat, so it's his side").

## Worked example — "who do I know in Berlin?"

1. `graph-tools__people_for(["Berlin","Берлин"])` → ranked contacts + evidence.
2. Read the evidence per person and CLASSIFY: *"Вера — 'живёт в Берлине' → resident, top pick. Jonas
   — met at a Berlin bar → local. Павел — only booked your flights → logistics, not a person to meet.
   Ильин — declined a Berlin invite → skip."*
3. Cross-check goals (`Profile/me.md`, `vault-fs search`), then give a short ranked "who to meet" list, each line
   citing the fact.

## Notes

- **Calendar/email aren't wired as live channels yet** — time-grounding comes from Graphiti fact dates +
  the vault, not a live calendar. Don't claim to read the user's calendar.
- For a single person, prefer the `people` skill; `advise` is for cross-source, decision-oriented synthesis.
- The roster that grounds `graph-tools` is what the user curates in the People panel — so results sharpen
  as they curate (the tools re-read it live).
