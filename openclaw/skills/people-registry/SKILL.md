---
name: people-registry
description: "The user's people database (who is who across Telegram, contacts, calendar, email, phone, meeting voices). Use to look someone up, merge or separate people, add emails/phones/nicknames, and answer the daily '👥 Same person?' questions."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# people-registry

One record per real person, with every identifier (Telegram id, email, phone, meeting voice) and every
name they go by (any script, nicknames). People that share an identifier are merged automatically, unless
their first names differ (then the user is asked); everything else is merged only when the user says so.
A name a program guessed for someone (from a chat, a learned spelling) that is another first name, or the
name of a record merged in that is, is never added on its own: the user is asked "is this their name?".
The user's own name is never given to anyone else, and a name the user removed never comes back.

To *answer a question* about someone (who is X, X's email, when did we last talk, what did we discuss),
call `graph-tools__ask` with the question instead — it includes the registry identifiers. Use this
skill to look up or change registry records.

Run `python3 {baseDir}/people.py <command>`. `<who>` = a name, email, phone or person id (`p_…`). If a
name matches several people the script lists them with ids - ask the user which one, then use the id.

| User says | Command |
|---|---|
| "who is Sasha Ivanov" / "what's Ira's email" | `show "Sasha Ivanov"` |
| "find everyone called Ilya" | `find Ilya` |
| "Ira Polevaya and Ира Полевая are the same" | `same "Ira Polevaya" "Ира Полевая"` |
| "these are different people" | `different <who> <who>` |
| "Victor's email is v@x.io" / "his phone is +33…" | `add Victor email v@x.io` / `add Victor phone +33…` |
| "Sasha from badminton is Alexander Petrov" | `alias "Alexander Petrov" "Sasha from badminton"` |
| "call him Alex Petrov" | `rename <who> "Alex Petrov"` |
| "that email isn't Sasha's" | `split email s@x.io` |
| "what's left to confirm" | `queue 5` (preview, asks nothing) |
| "BotFather isn't a person, it's a bot" / "that's a channel" | `not-person BotFather bot` (or `channel`, `group`, `junk`) |
| "what did I mark as not a person" | `not-people` |
| "Pink Noise is a person after all" / "undo that" | `person "Pink Noise"` |

`not-person` takes a record out of the user's people for good: lists, graphs and circles, links to the
graph, reconnect suggestions and lookups; re-imports keep it marked. Only when the user says so; `person`
undoes it.

## Editing people in Obsidian

The user can also edit `People/<Name>.md` notes in Obsidian (synced every ~10 min by `people_notes.py`):
add or remove names in `aliases`, add `emails` / `phones` (a shared one merges the two people), put
`[[Other Person]]` in `same_as` (merges them and folds the other note into this one) or in `not_same`
(never suggested again), or rename the file (renames the person). Deleting a note stops it coming back
until the user tells you something new about that person. `person_id`, `telegram` and `last_contact`
are filled automatically, and the block between `<!-- people:start -->` and `<!-- people:end -->` is
regenerated; anything else in the note is the user's. If a hand-written note isn't picked up (its name
matches several people), ask the user which person it is and add `person_id: p_…` to its frontmatter.

## The daily "👥 Same person?" message

Each question is `q<id>` followed by lettered records `a) b) c)`; the message ends `ref: people-queue`.
When the user replies to it, run one `answer` per question they addressed:

- "q12 same" → `answer q12 same` (all records are one person)
- "q13 different" / "q13 no" → `answer q13 different`
- "q14 skip" / "not sure" → `answer q14 skip`
- "q12 a c same" → `answer q12 same a c` (a and c are one person; the others are someone else)
- "all same" → `answer` same for every question in the message
- "accept all exact names" → `accept-exact` (merges every pair with exactly the same full name)

The same message may hold a "🏷 Is this their name?" part: questions `n<id>`, each a name and a person.

- "n7 yes" / "n7 same" → `answer n7 same` (the name is theirs)
- "n8 no" / "n8 different" → `answer n8 different` (someone else's name: never added to them again)
- "n9 skip" → `answer n9 skip`
- "is Evan really Peter?" with a reason to ask → `ask-name <who> "Evan" "<why>"` (asked again in the next message)

Relay results briefly ("Merged 3, kept 1 apart"). Lines starting with ⚠️ are failures - say so.
Never merge on your own initiative: only when the user said two people are the same.
