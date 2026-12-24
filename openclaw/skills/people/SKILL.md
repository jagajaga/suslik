---
name: people
description: "Answer 'what do you know about <person>?' (and 'what is X to Y?') from the grounded graph using the roster-aware graph-tools, and maintain a human-readable People/<Name>.md note in the vault — separating facts the user explicitly stated from facts DERIVED from chats (tagged + hedged)."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] },
      },
  }
---

# people

Project what the grounded graph knows about a person into a clean vault note, and keep it honest about
certainty.

## Answering "what do you know about <Name>?"

**Call `graph-tools__ask` first** (Codex exec uses `tools.graph_tools__ask`, catalog mode uses `MCP.graphTools.ask({question: "<the user's question, verbatim>", terms: […], guesses: […]})`; what goes in
`terms` and `guesses` is in the tool's own description)
for any question about a person or the user's life — who someone is, their email/phone, last contact,
meetings, emails, chats. It resolves the name through the registry and returns one dated, cited evidence
pack from every store; use the steps below only to dig deeper.

Optionally call **`graph-tools__context_pointers(text)`** first with the raw user message to catch roster contacts you might otherwise miss (zero LLM calls, fail-open; returns canonical names + one-liner each).

1. **`graph-tools__about(Name)`** → the primary view: a graph summary + facts from THEIR OWN chat with
   current ones separated from superseded ones, plus how OTHER chats refer to them. This is roster-grounded
   (the right person, with perspective), unlike a flat search.
2. **`graphiti__search_memory_facts(Name)`** → semantic top-up / to catch facts where the name differs.
3. **Verify before citing.** Each fact line ends with a citation token `⟦id⟧`. Collect the ids you plan
   to use and call `graph-tools__verify(refs=[...])`. Drop any id returned as **invalid** — never cite a
   fact not confirmed in the graph. This prevents hallucinated references.
4. Answer with the **current** picture (superseded facts only as past: "used to live in Munich; moved to
   Berlin in 2026"). Use `valid_at` for "since when". **Cite** each claim with its `⟦id⟧` (valid ids only).
5. **Structure your answer** as:
   - Summary prose (the current picture of the person).
   - **Citations** — each substantive claim mapped to its `⟦id⟧`.
   - **Gaps** — what the graph does NOT know or where coverage is thin/stale. Name specific gaps rather
     than hedging vaguely. Examples: *"No current city in the graph — last mention was 2024."*,
     *"No facts about professional role — only inferred from chat context."*

### One person across every source

`about`, `trajectory` and `relationship` accept a person id (`p_…`) as well as a name, and join ALL of
that person's Telegram chats and email threads (via the people registry). If a name matches several
people the tool returns a short list (`Name (p_…) — hint`): ask the user which one they mean, then call
again with the id — never guess. If the reply notes other registry records with the same name, mention
it when it matters (the user can merge them: "X and Y are the same"). `context_pointers` lines show
`Name (p_…)`; pass that id to `about`.

## Answering "what changed about X?" / "where is X now?" / "what's their history?"

Use **`graph-tools__trajectory(person)`** — returns a dated list of facts from oldest to newest, with
'(superseded)' on past states and '← current' on the present one. For "what's gone quiet?" or "who haven't
we heard about?" use **`graph-tools__staleness(days)`** — lists roster contacts with no new facts in N days.

## Answering "how do I know X?" / "who could introduce me?" / "which crowd is X from?"

Use **`graph-tools__connection(X)`** (or `connection(X, source=Y)` for two other people): where they meet
directly, mutual contacts and, if there is no direct tie, the shortest chain of people — every line with a
`⟦id⟧` to verify. **`graph-tools__circles(X)`** gives X's circle (the people linked to each other around X);
`circles()` alone lists all of the user's circles.

## Answering "what is X to Y?" / "what does X think about Y?"

Use **`graph-tools__relationship(X, Y)`** — facts linking them, grouped by WHOSE chat. Report the
interactions and be honest about perspective and limits: relationships are captured as *interactions*, and
stated *opinions* are rare — say "their working relationship looks like …; I don't have X's own words about
Y" rather than inventing sentiment.

## Writing / updating People/<Name>.md

`People/` notes are created and kept in sync with the people registry by `people_notes.py` (every ~10
min). Each note has registry-managed parts. **Never remove or rewrite them**:

- frontmatter keys `person_id`, `aliases`, `telegram`, `emails`, `phones`, `last_contact`, `tags`
  (keep `person`; you may add tags), `same_as`, `not_same`;
- the generated block between `<!-- people:start -->` and `<!-- people:end -->` (where they appear:
  Telegram chat, recorded meetings, calendar, sources).

Find the note by person, not by guessing a file name: `python3 {baseDir}/../people-registry/people.py show
"<Name>"` prints the person id (`p_…`); the note is the one in `People/` whose `person_id` matches (the
file name can differ, e.g. `Ivan Petrov (2).md`). Only create `People/<Name>.md` yourself if no note has
that `person_id`, and then put `person_id: <id>` in its frontmatter.

Use `vault-fs` to edit the note: read it, keep the frontmatter as it is and only add/update your own keys
(`city`, `confidence`), and write your sections **below the managed block**, never inside it:

```markdown
---
person_id: p_…            # registry keys: leave exactly as they are
aliases: …
…
city: <if known>
confidence: derived        # if the note is built mostly from inferred chat facts
---
<!-- people:start -->
…generated by the sync, don't touch…
<!-- people:end -->

## Known (current)
- <fact> — _since <valid_at>_ · source: <episode/chat or note>

## Earlier / superseded
- <old fact> — _<valid_at>–<invalid_at>_

## Derived (from chats — unconfirmed)
- _seems to_ <derived fact> · per Telegram chats   <!-- hedge; never assert -->
```

New names, emails or phones you learn go into the registry (people-registry skill: `alias`, `add`), not
into the managed keys by hand: the next sync rewrites those keys from the registry.

## Discipline (important)

- **Separate explicit from derived.** Facts the user told you directly are asserted; facts inferred from
  message history go under "Derived" and are **hedged** ("seems to", "per chats") and tagged
  `confidence: derived`.
- **Never invent or assert unverified facts about a real person.** When unsure, hedge or omit. This note
  syncs to the user's devices — accuracy matters.
- Read the existing note before rewriting; preserve any sections the user edited by hand, the
  registry frontmatter keys and the `people:start`/`people:end` block.
- These notes are projections of the graph; the graph (Graphiti, via `graph-tools`) is the source of truth.
