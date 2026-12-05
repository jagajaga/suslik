# The vault contract

The vault (`VAULT_HOST_DIR`) is a folder of Markdown notes. Importers write notes into it;
feeders, search and the proactive jobs read them back **with regular expressions, not a Markdown
or YAML parser**. This file states what those expressions require, per source, so that a note
written by something else (an adapter, a script of yours, your own hands) is picked up.

It was derived from the readers' code. Where a writer and a reader disagree, or a reader accepts
more or less than the writer produces, that is said under "Parser notes".

All examples are synthetic: the owner is "Alex Example" (`OWNER_NAME`), contacts are invented.

| Source | Folder | Written by | Fed to the graph by |
|---|---|---|---|
| [Telegram](#telegram) | `Telegram/<slug>/` | `telegram-backup/bin/build-vault.py`; `scripts/import-export.py` | `graphiti-feeder/feeder.py` |
| [WhatsApp](#whatsapp) | `WhatsApp/<slug>/` | `scripts/whatsapp-render.py`; `scripts/import-export.py` | nothing yet |
| [Gmail](#gmail) | `Gmail/<account>/<person>/` | `gmail-importer/gmail_backup.py` | `graphiti-feeder/gmail_feeder.py` |
| [Calendar](#calendar) | `Calendar/<YYYY>/` | `scripts/calendar-export.py` | nothing (a JSON sidecar is used instead) |
| [Diary and captured notes](#diary-and-captured-notes) | `Daily/`, your own folders | you; `openclaw/skills/capture/capture.py` | `graphiti-feeder/notes_feeder.py` |
| [People](#people) | `People/` | `openclaw/skills/people-registry/people_notes.py` and you | not fed; it is a view of the people registry |
| [Memory summaries](#memory-summaries) | `Memory Summaries/` (`MEMORY_SUMMARY_DIR`) | `scripts/memory_consolidate.py` | not fed; indexed as summaries, never as records |
| [Real Meetings](#real-meetings) | `Real Meetings/<YYYY-MM-DD>/` | the meeting-sync service | `graphiti-feeder/meetings_feeder.py` |

Every `.md` file anywhere in the vault is also read by full-text search
(`graph-tools/vault_search.py`, `openclaw/skills/vault-fs/vault.py`): fixed-string `grep` over
`*.md`. Search needs no format at all. Non-Markdown files are never read; media does not belong
in the vault (the live pipelines keep it in an encrypted store and link to it).

## The message block (Telegram, WhatsApp, Gmail)

The three chat-like sources share one grammar, and one parser: `feeder.parse_messages()`.

```
**2024-01-01 09:00 · Bella Fictional**  
The view from the lake house.
Second line of the same message.

**2024-01-01 09:02 · Alex Example**  
Looks great
```

- A message starts at a **header line**: `**`, `YYYY-MM-DD HH:MM`, space, `·` (U+00B7, not a
  hyphen or a bullet), space, the sender, `**`, then optional trailing spaces, and nothing else
  on the line. The feeder's expression is
  `^\*\*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) · (.+?)\*\* *$`.
- Everything up to the next header line is that message's text.
- The time is **UTC**, to the minute. The feeder stamps it as UTC without looking at any zone.
- The **sender is the identity**. A message is the owner's when the sender equals `OWNER_NAME`
  exactly; anything else is someone else. There is no other owner marker.
- Order in the file does not matter to the feeder (it sorts). The writers emit oldest first, and
  `proactive/world.py` and `graph-tools/ask.py` read the *tail* of a note for "latest messages",
  so keep notes oldest first.

**What breaks.** A header with a hyphen instead of `·`, a date like `1/1/2024`, seconds in the
time, or text after the closing `**` is not a header: the line and its message become part of the
previous message's text. A sender containing `*` ends the bold run early; the feeder still reads
it, `graph-tools/ask.py` (`[^*]+`) does not. A line of message text that itself has the header
shape starts a new message — `scripts/import-export.py` writes such a line with a leading
backslash.

**Parser notes** (all in `feeder.clean_text` / `parse_messages`):

- The feeder joins a message's lines with spaces, removes anything of the form `<...>` (meant
  for the `<audio>`/`<video>` players the renderers emit — text you typed in angle brackets
  goes too), and drops a message whose text is then empty.
- **Media lines.** The renderers write a label line per attachment (`🖼 Photo`, `🎤 Voice
  message · 0:18`, `🎬 Video`, `⭕ Video message`, `🎵 Audio`, `🩷 Sticker`, `🎞 GIF`,
  `📎 <file name>`, `📍 Location`, `📊 Poll`, `👤 Contact`), followed by ` _(missing)_` when the
  file is not in the media store, or wrapped in a link/embed when it is. The feeder drops a
  media line by its shape, never by its label: a whole-line `![label](url)` or `[label](url)`
  whose URL points into the media store (`…/media/…`), the label line right above an
  `<audio>`/`<video>` player, and a line ending in `_(…)_` (the "missing" mark). A bare label
  with no such shape (a text import rendered with an empty missing mark) stays message text.
- `feeder.parse_chat()` merges all notes of one folder and feeds a message once per
  (minute, sender, text). Two identical messages from one person inside one minute are fed once.

## Telegram

**Path.** `Telegram/<slug>/<slug>.md`; chats above 10 000 messages are split into
`<slug> (YYYY).md`, one per year. Restored history sits beside it as `<slug>-Restored.md`,
adapter imports beside a live note as `<slug>-Import.md`. The slug is the chat name with
whitespace and `/ : \ " ,` turned into `_`, at most 60 characters
(`telegram-backup/bin/backup.sh`, `slug()`).

**Reader's view of the folder.** `feeder.discover_chats()` takes every sub-folder of
`Telegram/` that contains at least one `*.md` directly in it, and reads **all** of them as one
chat. File names inside the folder do not matter to the feeder; the folder name is how you
select a chat (`--chats <folder>`).

```
---
tags: [telegram]
aliases: ["Bella Fictional"]
chat_id: 100000002
---

# Bella Fictional

> Telegram · private · 2 messages · oldest first

**2023-12-31 22:15 · Bella Fictional**  
Happy new year!
See you at the lake house?

**2023-12-31 22:16 · Alex Example**  
Yes
```

| Element | Needed by | If absent |
|---|---|---|
| `chat_id: <digits>` | feeder (watermark key; grounded namespace `tg_<id>` / `tgchat_<id>`), `proactive/world.py` and `people_notes.py` (link chat ↔ person) | feeder falls back to the folder name as key; the proactive jobs and People notes ignore the chat |
| `aliases: ["<name>"]` (first quoted item) | feeder: the chat's display name, used in episode names | the `# ` heading, else the file name |
| `> Telegram · <kind> · N messages · …` | feeder: `<kind>` = `private`, `group` or `channel`; `people_notes.py`: `N` | kind `unknown` (treated as a group when grounding); no count on the People card |
| `tags: [telegram]`, `# Title` | nobody (Obsidian) | — |
| message blocks | everyone | an empty chat is skipped |

In a `private` chat, `chat_id` is the **partner's Telegram user id**; the roster
(`scripts/build-roster.py`) and the people registry key on it. Extra frontmatter keys are
ignored (the adapter adds `source:`).

**Readers.** `graphiti-feeder/feeder.py` (graph), `proactive/world.py` (`telegram_chats`,
`recent_telegram`, `monthly_counts` — nudges, brief, promises), `people_notes.py` (chat link,
count and last date on People cards), `graph-tools/ask.py` (`chat_lines`, `chat_first_last`),
full-text search.

**Read-only, and what is changed.** The gateway mounts `Telegram/` read-only (`stack/compose.yml`):
the assistant cannot edit it. `build-vault.py` regenerates a chat's notes in the staging folder and
removes there the old ones it did not write this run. `daily.sh` (and a restore or import) then copies
staging into `VAULT_HOST_DIR/Telegram` with `owned_notes.py copy`, which follows the rule in
"Notes an importer may change" below: it never deletes, never puts a folder where a file is, never
follows a link, and replaces a note only if it still has the hash the job recorded. **A note you
edited stays as you left it and gets no new messages** (the log counts such notes, without names).
`daily.sh` refuses to copy when staging and the notes are the same folder or one is inside the other.
An extra account (`TELEGRAM_ACCOUNT=<label>`) has its own staging and ledger, and its daily run, restores
and imports copy into `Telegram/_<label>/` the same way; no account's run replaces another's notes.

**Watermark.** `feeder-state.json` (volume `graphiti_feeder_state`), one entry per chat, keyed
by `chat_id`, or by folder name when there is none.

- `FEEDER_WATERMARK_MODE` unset (`maxts`): the entry is the newest message time fed. Anything
  older that appears later — an import of earlier history — is **silently never fed**.
- `daykey` (what `feeder-incremental.sh` expects): the entry is the set of days fed. A new day,
  old or recent, is fed; **new messages on a day already fed are not**.

Adding or changing `chat_id`, or renaming a folder that has none, changes the key: the chat is
fed again from the start. Import a chat's history *before* its first feeder run when you can.

**Parser notes.**
- The chat_id expression is `^chat_id:\s*(\d+)`: a negative id does not match and counts as
  absent. `world.py` and `people_notes.py` treat every all-digit `chat_id` as a person's user
  id without looking at the kind line (their comments say groups have negative ids; the live
  renderer writes group ids without a sign).
- `build-vault.py`'s docstring says "newest-first"; it writes oldest first, as the header line
  says.
- `feeder.ground_chat()` (with `FEEDER_GROUNDED=1`) rewrites every sender of a `private` chat
  that is not `OWNER_NAME` to the partner, so in a 1:1 note the partner's exact spelling is not
  significant; in groups it is the member's identity.

## WhatsApp

Same note as Telegram, with these differences:

```
---
tags: [whatsapp]
aliases: ["Bella Fictional"]
chat_id: 15550100199
---

# Bella Fictional

> WhatsApp · private · 1 messages · oldest first

**2023-12-31 21:15 · Bella Fictional**  
🖼 Photo _(missing)_

The view
```

- **Path.** `WhatsApp/<slug>/<slug>.md` (or `<slug> (YYYY).md`); chats of a second WhatsApp
  account under `WhatsApp/+<number>/<slug>/`. Slug: `whatsapp-render.py` `slugify()` (spaces to
  `_`, path-unsafe characters to `_`, 100 characters).
- `chat_id` is the partner's phone number in digits (the part of the JID before `@`). A chat
  export does not contain it; the adapter writes it only when you pass `--chat-id` or the chat
  is named by its number.
- In a private chat the partner's messages are signed with the **chat name**, the owner's with
  `OWNER_NAME`; in a group each member's name as WhatsApp shows it.

**Readers.** Full-text search, `graph-tools/ask.py` (`chat_lines`, `chat_first_last`) and the graph feeder
`graphiti-feeder/whatsapp_feeder.py` (namespaces `wa_<phone>` / `wachat_<group id>`, groups of at most 25
members; docs/modules/whatsapp.md). The proactive jobs and the health check read the sidecar
`whatsapp-importer/data/whatsapp-messages.jsonl`, which only `whatsapp-render.py` writes.

**What is changed and deleted.** `scripts/whatsapp-import.sh` runs `whatsapp-render.py --prune` on
every run. It follows the rule in "Notes an importer may change" below, with the ledger in
`whatsapp-importer/data/owned-notes.json`. A note, an old split note (`<slug>.md`, `<slug> (…).md`)
or a chat folder this run did not write is rewritten or deleted only if it starts like a note of this
job (its whole header, then the `**` of the first message) **and** still has the hash the job recorded.
A chat folder is deleted only if every entry passes, and never through a link. A folder named like a
stale note, or a linked chat folder, still stops the run.

**A note you edited stays as you left it and gets no new messages.** So does any file of yours at a
note's path, and a chat whose folder is a link or a file. Old text of the job can stay beside your
files (search, sync, backups and the graph can use it). A file that is not `.md` in a kept folder can
make the import fail at its check; it is never deleted. An older version of the renderer deletes as
it did before.

## Notes an importer may change

An importer may change or delete only a note it can prove it wrote: `scripts/owned_notes.py` records
the sha256 of every note a job writes in a ledger on the job's data volume (never in the vault), and
replaces or deletes a note only while it still has one of those hashes. A user's file, an edited note
(also changed line endings), a link, a folder, a path through a link and a file where a folder must go
are left alone. A note from before the ledger is taken over only with proof: it equals what the job
would write, it is an earlier render that the new one only extends (`grew_from`), or (Telegram) it
equals what the last copy put there. Every importer must pass `tests/test_owned_notes_contract.py`;
that test also fails for a new file that writes into the vault without a driver there.

## Gmail

**Path.** One note per correspondent and year:
`Gmail/<account label>/<Person>/<Person> (YYYY).md`, the year being that of the thread's last
message. Threads with two or more other senders go to
`Gmail/<account label>/Threads/<YYYY>/<subject>.md`; what the classifier dropped is listed in
`Gmail/_filtered/`. (The docstring at the top of `gmail_backup.py` still describes an older
`<YYYY>/<MM>/` layout.)

```
---
tags: [gmail]
account: alex@example.com
email: bella@example.com
aliases: ["Bella Fictional", "bella@example.com"]
---

# Bella Fictional

> Gmail · personal · 1 conversations

## Lake house keys
_2024-01-02 · 2 msgs_

**2024-01-02 10:00 · Bella Fictional**  

Keys are under the mat.

**2024-01-02 10:30 · Alex Example**  

Thanks!
```

| Element | Needed by | If absent |
|---|---|---|
| folder `Gmail/<account>/<Person>/` | `gmail_feeder.py`: every folder under an account except `Threads` and names containing `_filtered` is a correspondent; all its `*.md` are merged | — |
| `email:` | feeder: namespace `gmail_<sanitised address>`, watermark key, sender classification; `ask.py` `gmail_hits` | the folder name is used as a pseudo-address |
| `aliases: ["<name>", …]` | feeder: canonical name of the correspondent | `# ` heading, else the folder name |
| `account:` | feeder: text of the episode description | empty |
| `## <subject>` + `_YYYY-MM-DD · N msgs_` | `ask.py` only (list of conversations) | no conversation list |
| message blocks (UTC) | feeder | nothing to feed |

**Parser notes.**
- The feeder uses the chat parser unchanged, which knows nothing about `## ` sections: the next
  thread's `## subject` and `_date · N msgs_` lines are appended to the **last message of the
  previous thread**.
- Thread notes under `Threads/` are never fed to the graph; search and `ask.py` read them
  (frontmatter `thread_id`, `participants`, `participant_emails`).
- A sender is grounded as the owner only when it equals `OWNER_NAME` (case-insensitive) or one
  of `FEEDER_SELF_ALIASES`; the renderer writes the `From:` display name as it was sent.
- Correspondents classified `self` (the `OWNER_EMAIL*` settings), `system` or `marketing` are
  skipped unless `GMAIL_SKIP_TIERS` says otherwise. A correspondent the owner wrote to is a person;
  any other gets one LLM verdict (the feeder's own provider), cached in
  `<GMAIL_STATE_FILE>.sender-tiers.json`; one the LLM could not judge is deferred to the next run.

**Read-only.** `gmail_backup.py` rebuilds each note from its journal
(`DATA_DIR/gmail/sections.<label>.jsonl`) and overwrites it when the content differs.

**Watermark.** `gmail-feeder-state.json`: per `<account folder>/gmail_<address>`, the set of
days fed (always day-key). Changing a note's `email:` changes the key and the graph namespace.

## Calendar

**Path.** `Calendar/<YYYY>/<YYYY-MM-DD>.md`, one note per day that has events. No frontmatter.

```
# 2024-01-05 — Calendar

## 10:00–11:00 · Boat inspection
*personal / Alex Example*
- location: Lake Marina, Pier 2
- attendees: alex@example.com, bella@example.com
- notes: Bring the papers.

## all day · Bella's birthday
*personal / Birthdays*
```

**Readers.** `graph-tools/ask.py` (`calendar_hits`, `travel_around`): opens the day's file by
its path and takes every line starting with `## ` as an entry (`<when> · <title>`); search.
Times are the event's own local time, not UTC.

**What breaks.** A day note anywhere else than `Calendar/<YYYY>/<YYYY-MM-DD>.md` is not found
when a question names that day. Entries must be `## ` lines; other heading levels are skipped.

**Not the source of truth.** People cards, the proactive brief and meeting-sync do not read
these notes. They read `data/calendar-events.jsonl` and `data/calendar-upcoming.jsonl` in the
repo (one JSON object per line: `account`, `calendar`, `id`, `summary`, `start`, `end`,
`all_day`, `location`, `attendees` (addresses), `attendee_names`, `self_email`, `organizer`,
`description`). A hand-written day note is searchable and answers "what was on that day", and
nothing else. `calendar-export.py` regenerates every day note from the full event set on each
run; there is no watermark, and no graph feeder for calendar yet.

## Diary and captured notes

Two writers, one reader.

**Captured notes** — `capture.py` appends to `<category>/<YYYY-MM-DD>.md` (default category
`Daily`), creating it with a date heading:

```
# 2024-01-05

- 09:12 — Bella moves to Madrid in March #people _(via telegram)_
- 18:40 — idea: rent the lake house for the team offsite
```

**Your own notes** — any `.md` in a folder listed in `config/rules/notes_folders.json`,
`default_folders` and `own_writing_folders` together (neutral default `notes_folders.example.json`:
`Diary` and `Daily`):

```
---
date: 2024-01-05
---
**2024-01-05 21:30**

Long day. Bella called about the keys; I promised to send the papers by Friday.
```

**Reader.** `notes_feeder.py`, one `text` episode per file (sub-folders included), namespace
from the rules (`namespaces`, else `notes_<folder in lower-case ASCII>`). `notes-incremental.sh`
runs it every three hours (not at 03:45, before the backup), at most `NOTES_PASS_EPISODES` (100)
notes a pass, under the subscription's pause and the memory-import cap.

- **Date** of the entry, first that matches: a `**YYYY-MM-DD**` or `**YYYY-MM-DD HH:MM**` in
  the body; frontmatter `date:`, `created:` or `day:`; `YYYY-MM-DD` (or `YYYY.MM.DD`) in the
  file name; a file name starting `YY.MM.DD`; the file's modification time. Without a time, noon
  UTC.
- **Body**: the note minus frontmatter and minus that first bold date. Only the first 6 000
  characters are fed (`NOTES_MAX_CHARS`); the rest is cut without notice. An empty body is
  skipped.
- Frontmatter is recognised only as `---` on the first line … `---` on its own line.
- **Never another source's folder.** A listed folder that is, is inside, or holds the vault
  folder of another source (Telegram, WhatsApp, Gmail, meetings, the calendar, the timeline, the
  assistant's own chat, a connector's `vault:` store) is not fed, and Memory ▸ Notes says so
  (`graphiti-feeder/notes_folders.py`, `scripts/sources.py other-folders`).

**Watermark.** `notes-feeder-state.json`: `files`, per path relative to the vault, the sha256 of
the file as fed. A file is fed once, and **fed again when its content changes** (a `Daily` note
fed in the morning is fed again with the evening's text; the earlier episode stays). A file
changed in the last hour (`NOTES_QUIET_S`) waits for a later run. Renaming or moving a file feeds
it again as a new episode. A run stopped by `--max-episodes` or by the subscription's pause saves
what it fed; the next run goes on from there.

**Parser notes.**
- A run by hand goes through the wrapper (`./notes-incremental.sh --dry-run`): the feeder sends
  nothing unless it is told which folders other sources feed (`NOTES_OTHER_FOLDERS`).
- `graph-tools/ask.py` searches "the user's own writing" in the `own_writing_folders`. A folder
  outside that list is still found by full-text search.

**Read-only.** Nothing regenerates these notes. The assistant can write here (`capture`,
`vault-fs`); `scripts/vault-snapshot.sh` keeps hourly snapshots.

## People

**Path.** `People/<Name>.md`, one note per person. The identity is the `person_id` key, never
the file name. The note is two-way: `people_notes.py` (job `people-notes`) writes the
registry's view into it and reads your edits back.

```
---
person_id: p_0a1b2c3d4e
aliases:
  - Bella
  - Bella Fictional
telegram:
  - "100000002"
emails:
  - "bella@example.com"
phones:
  - "+15550100199"
last_contact: 2024-01-02
tags:
  - person
same_as: []
not_same: []
---
<!-- people:start -->
- **Telegram:** [[Telegram/Bella_Fictional/Bella_Fictional|Telegram chat]] · 2 messages · last 2023-12-31
- **Sources:** Telegram, Contacts
<!-- people:end -->

Met at the lake in 2019. Allergic to peanuts.
```

- Lists may be written either way (`[a, b]` on one line, or `- item` lines); the sync writes
  `- item` lines and `[]` for an empty list.
- **Owned by the sync:** the frontmatter keys `person_id`, `aliases`, `telegram`, `emails`,
  `phones`, `last_contact`, `tags`, `same_as`, `not_same`, and everything between the two
  `people:` comment markers. Do not edit the block; `person_id` is restored if changed.
- **Yours:** every other frontmatter key and all text outside the block, kept byte for byte.
  `graph-tools/ask.py` (`people_note`) quotes the text *below* the block as "user notes".
- **Edits read back:** added or removed aliases; added e-mails and phones (removals are logged,
  not applied); `same_as: [[Other]]` merges two people; `not_same: [[Other]]` keeps them apart;
  renaming the file renames the person; deleting it is remembered.
- **A hand-written note** with no `person_id` is adopted when it resolves to exactly one known
  person: by an e-mail, phone or Telegram id in its frontmatter, else by a name of at least two
  words (file name, `name:`, `aliases`). A first name alone never matches.

**State.** Table `note_state` in the people registry database (what was last written per
person), not a file in the vault. **What breaks:** frontmatter that does not start on line 1
with `---`; two notes carrying the same `person_id`; a note for someone the registry does not
know yet (it stays unadopted until they appear in Telegram, a meeting, the calendar or your
contacts).

## Memory summaries

**Path.** `Memory Summaries/Timeline.md` (the owner) and `Memory Summaries/People/<Name>.md` (the people he deals
with most); the folder is `MEMORY_SUMMARY_DIR`. Written by the consolidation job (`memory-consolidate.sh`,
docs/MEMORY.md). A note is rebuilt from the job's state only while it is the one the job wrote
(`scripts/owned_notes.py`). A note you edit is left as you made it, and is written afresh once you delete it.

**Format.** Frontmatter `derived: true`, `subject: owner` or `person:<id>`, `generated: YYYY-MM-DD`,
`statements: N`. Then one `## YYYY` section per year, newest first, and one line per statement:

    - **2016-02** Moved to Brenwal. ([[Telegram/Ada Sample/2016|2016-03-04]]; [[Diary/2016-06-10|2016-06-10]])

Each link is a record the statement rests on (vault path without `.md`, and its day). A statement that rests on a
graph fact whose record was not found names the fact's episode instead (`memory: <episode>, <day>`).

**Readers.** The raw-text index indexes the folder; `ask` marks its passages as summaries, not records. The
consolidation job never uses it as evidence. No feeder sends it to the graph.

## Real Meetings

**Path.** `Real Meetings/<YYYY-MM-DD>/<HH-MM> <Title> — <Names>.md`. Written by the
meeting-sync service (Suslik's meetings server, `suslik/meetings/`; service `meeting-sync` in
`stack/compose.yml`).

```
---
date: 2024-01-05
time: "10:00"
duration: "42:10"
speakers: 2
language: en
source_file: "2024-01-05 10-00.m4a"
place: "Lake Marina"
event: "Boat inspection"
invited: ["Bella Fictional", "Carl Madeup"]
meeting_id: 20240105-100000-0a1b2c3d
speaker_1: "Alex Example"
speaker_2: "Bella Fictional"
tags: [meeting]
---

# Boat inspection

## Summary

The hull is fine; the engine needs a service before spring.

## Key points

- Hull inspected, no damage.

## Decisions

- Service the engine in February.

## Action items

- [ ] Book the mechanic (Alex Example)

## Speakers

- **Alex Example** (speaker 1)
- **Bella Fictional** (speaker 2)

## Transcript

**[00:00:05] Alex Example:** So what did you find?

**[00:00:09] Bella Fictional:** The hull is fine.
```

| Element | Needed by | If absent |
|---|---|---|
| `meeting_id:` | `meetings_feeder.py` (watermark key), `people_notes.py` | **the note is not fed**; People uses the file name |
| `date: YYYY-MM-DD` | feeder | **the note is not fed** |
| `time: "HH:MM"` | feeder | `12:00`; any other shape and the note is not fed |
| `speaker_<n>:` | feeder (who spoke), `people_notes.py` (links a person when the name has two words or more), `ask.py` | "participants unknown" |
| `place`, `event`, `invited: ["…", "…"]` | feeder, `ask.py` | left out |
| `# Title` | feeder, `ask.py` | "Meeting" / the file name |
| `## Summary`, `## Key points`, `## Decisions`, `## Action items`, `## Transcript` | feeder (these five names exactly; other sections such as `## Speakers` are not read), `ask.py` (`Summary`, `Decisions`, `Action items`) | left out |
| transcript lines `**[HH:MM:SS] Name:** text` | feeder (rewrites them to `[HH:MM:SS] Name: text`) | fed as written |
| folder depth `Real Meetings/<one folder>/<note>.md` | `people_notes.py`, `ask.py` (glob `*/*.md`) | the feeder walks any depth; the other two do not see the note |

**Parser notes.**
- Frontmatter is read line by line as `key: value`; quotes are stripped. A YAML block list
  (`invited:` followed by `- name` lines) is **not** read: `invited` must be one line,
  `["a", "b"]`, double-quoted.
- `date` + `time` are stamped as UTC, whatever zone the writer meant.
- Only the beginning of the transcript is fed: the episode is capped at 9 000 characters
  (`MEETINGS_MAX_CHARS`), summary first.
- `ask.py` takes names from the part of the file name after ` — ` as participants.

**Watermark.** `meetings-feeder-state.json`: the `meeting_id`s fed. A note is fed once, and
only when it has not been modified for 24 hours (`--min-age-hours`), so that voices can be
named first. **Edits after it was fed are not picked up.** Proactive jobs do not read the
notes; they read meeting-sync's own job files (`MEETING_SYNC_DATA`).

## Bring your own data

The minimum for a hand-written note to be picked up, per source:

| You want | Write | Minimum |
|---|---|---|
| a chat in the graph | `Telegram/<Folder>/<anything>.md` | message blocks with `**YYYY-MM-DD HH:MM · Sender**` headers in UTC, your own messages signed exactly with `OWNER_NAME`. Add `chat_id:` (digits) so the watermark survives a folder rename, and `> Telegram · private · …` for a 1:1 chat |
| mail with a person in the graph | `Gmail/<account>/<Person>/<anything>.md` | the same message blocks, plus frontmatter `email: <their address>` |
| a diary entry in the graph | `<Folder>/<anything>.md`, folder listed in `config/rules/notes_folders.json` or passed with `--folders` | any text; give it a date with `**YYYY-MM-DD**`, frontmatter `date:`, or a dated file name |
| a meeting in the graph | `Real Meetings/<YYYY-MM-DD>/<name>.md` | frontmatter `meeting_id:` (unique) and `date:`; a `## Summary` section; then leave it untouched for 24 hours |
| a note about a person | `People/<Full Name>.md` | nothing; it is adopted once the registry knows exactly one person by that two-word name, e-mail, phone or Telegram id |
| "what was on that day" | `Calendar/<YYYY>/<YYYY-MM-DD>.md` | `## <when> · <title>` lines |
| anything found by search | any `.md` anywhere | nothing |

A smallest valid chat note (no frontmatter at all) is just:

```
**2024-01-01 09:00 · Bella Fictional**  
Hello

**2024-01-01 09:02 · Alex Example**  
Hi!
```

saved as `Telegram/Bella_Fictional/Bella_Fictional.md`. The feeder then names the chat after the
file, keys its watermark on the folder name and treats it as a group of kind `unknown`.

Check before spending model calls — the feeders' `--dry-run` needs neither Docker nor a key:

```
TELEGRAM_DIR=/path/to/vault/Telegram STATE_FILE=/tmp/feeder-state.json \
  python3 graphiti-feeder/feeder.py --all --dry-run
```

It prints one line per chat with the number of episodes (chat-days) it would send. A chat that
is missing from the list, or shows fewer days than you expect, has headers the parser did not
accept.

Rules of thumb:

- Write times in UTC.
- Do not put media in the vault.
- Do not hand-edit `<slug>.md` under `Telegram/`, `WhatsApp/` or `Gmail/` while the matching
  live module is on; put your own file beside it under another name.
- A feeder never re-reads what its watermark says is done. To feed a changed note again you
  have to remove its entry from the state file (and accept duplicate facts in the graph).

## Trying the system with an export

You can fill the vault from exports you already have, without setting up any live backup.
`scripts/import-export.py` needs only Python 3.10+ and `config/instance.env` with `OWNER_NAME`
and `VAULT_HOST_DIR` (or `--owner-name` and `--vault`). It writes text only; attachments become
a `_(missing)_` line.

**Telegram.** In Telegram Desktop: open a chat → ⋮ → *Export chat history* (or *Settings →
Advanced → Export Telegram data* for all chats), format **JSON** (preferred) or HTML, photos
and files unticked. Point the script at the folder it creates (the one holding `result.json`
or `messages.html`):

```
scripts/import-export.py telegram ~/Downloads/ChatExport_2024-01-05 --dry-run
scripts/import-export.py telegram ~/Downloads/ChatExport_2024-01-05
```

- Private chats and groups are imported; add `--types private,group,channel` for channels,
  `--chats "Bella,Lake House"` to pick chats from a whole-account export.
- Your own messages are recognised by id: from the export itself (whole-account export), in a
  1:1 chat as "whoever is not the partner", else from `TELEGRAM_EXPORT_SELF_ID` /
  `TELEGRAM_OWNER_ID`, else by `--self-name "<your name in Telegram>"`.
- An HTML export carries no ids: pass `--chat-id <partner's user id>` if you want the chat
  linked to a person, and `--self-name` for a group. Use JSON when you can.

**WhatsApp.** In the app: open the chat → *More → Export chat* (Android) or the contact's
page → *Export Chat* (iPhone), **without media**. Send yourself the `.txt` or `.zip`, then:

```
scripts/import-export.py whatsapp ~/Downloads/"WhatsApp Chat with Bella Fictional.txt" --dry-run
scripts/import-export.py whatsapp ~/Downloads/"WhatsApp Chat with Bella Fictional.txt"
```

- The chat name comes from the file name, in any language: the part of it that is a sender's
  name, else what follows the part all exports passed together share ("WhatsApp Chat with "),
  else what follows the template's dash or connecting word. Pass `--chat-name` if you renamed
  the file.
- Export times are your phone's local time: `--tz Europe/London` (default `OWNER_TZ`).
- Day/month order is detected from the dates; if the export does not say, the import stops and
  asks for `--date-order dmy` or `mdy`.
- In a 1:1 chat you are whoever is not the partner. In a group pass `--me "<your name as the
  export shows it>"` unless it equals `OWNER_NAME` or `OWNER_FIRST_NAME`.
- Lines WhatsApp wrote itself are left out by their shape, in any language: no "Name: " part
  (Android), the invisible mark iPhone exports put on them, a quoted group subject cut at its own
  ": ". A body WhatsApp put in angle brackets ("<Media omitted>") and iPhone's "image omitted"
  kind of line become `📎 Media`; an iPhone export with one kind of omitted media only cannot
  tell that line from its other notices, and drops it. An Android export writes a deleted
  message like any message, so "This message was deleted" stays as text.

**Then.**

```
TELEGRAM_DIR=/path/to/vault/Telegram STATE_FILE=/tmp/feeder-state.json \
  python3 graphiti-feeder/feeder.py --all --dry-run          # what would be fed, free of charge
scripts/stack run --rm graphiti-feeder --chats Bella_Fictional --max-episodes 5   # feed a little
```

The second command needs the stack up and model keys set (docs/INSTALL.md); the first needs
nothing.

The imported chats are searchable by the assistant at once (full-text search needs no
feeder). WhatsApp chats are searchable but are not fed to the graph yet.

Running an import again is safe: it adds only messages that are not in the note yet, never
deletes, and never rewrites a note it did not create (a live backup's note gets a
`<slug>-Import.md` beside it instead). Import the oldest history first, or all of it before the
first feeder run: see "Watermark" under [Telegram](#telegram). If you later switch on the live
`telegram` module, its daily run replaces `<slug>.md` with its own, complete render; the live
`whatsapp` module doesn't delete the notes this tool writes, but it replaces an imported
`<slug>.md` at the path of a chat it writes (see [WhatsApp](#whatsapp)).
