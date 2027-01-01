# Memory

How the assistant remembers its owner's life, and how to check that it works. Database details are in
[MEMGRAPH.md](MEMGRAPH.md). The vault's folders and note formats are in [VAULT_FORMAT.md](VAULT_FORMAT.md).

## The parts

| Part | What it holds | Where |
|---|---|---|
| **The records** | Everything imported: Telegram and WhatsApp chats, Gmail, recorded meetings, the calendar, the diary and the owner's notes. The ground truth. | the vault (`VAULT_HOST_DIR`) |
| **The raw-text index** | Every vault note, cut into units (one per conversation-day for chats and mail; one per note otherwise), searchable with BM25. | `graph-tools/rawindex.py`, volume `graph_tools_rawindex` |
| **The memory graph** | Graphiti, a temporal knowledge graph on Memgraph. Each conversation-day, email thread, meeting, trip or diary entry becomes an episode, and an AI model extracts people, places and facts from it. Every fact links to its episodes and to the dates it was true. | `graphiti-feeder/`, Memgraph |
| **The people registry** | One entry per real person, with names in every script, phones, emails and chat handles. | `openclaw/skills/people-registry` |

## One identity across sources

Graphiti resolves an entity only inside its own namespace, and every chat and mail correspondent is a namespace. So
graph-tools gives the same real thing one `canonical_id` across all of them (`graph-tools/identity.py`). It runs
15 minutes after start and then daily (`GRAPH_IDENTITY_EVERY_H`; 0 turns it off), makes no AI calls, never merges
nodes, and can be undone by removing the property.

- `owner`: entities linked to the owner in the people registry, his 2+-word names, and his bare first name in a
  one-to-one chat whose partner does not share it.
- `person:<id>`: any other registry person, as linked by `link_people`.
- `name:<key>`: anything else whose folded name occurs in two or more namespaces, unless it is someone's full name
  or, on its own, someone's given name. Two people can share a name, so people are only joined through the
  registry.

Names written in different scripts (Cyrillic and Latin), and names that are also someone's given name, are not joined yet;
that needs an AI check of the ambiguous clusters.

## How a question is answered

The assistant's first call for any question about the owner's life is `ask` (graph-tools). It passes the question
and 4–8 search queries in each language his records are written in. That rule is in the `ask` tool's own description
and in the `suslik-memory` skill. `ask` returns one evidence pack:

1. **Passages from his own records.** These come from the raw-text index: the best units for the question and
   every query, ranked higher when they fall on the dates or years the question names. Each passage carries its
   vault path and date.
2. People, meetings, calendar, email and chat summaries, from the registry and the vault.
3. Graph facts on the topic, and those closest to the question by meaning.

Passages come first because the records hold more than the extracted facts do. On a private eval of 550 questions
over one owner's real data, the graph facts linked to the right episode held the answer for 49% of questions.
`ask` with passages first answered 61% of a 150-question sample, up from 48% before.

Half of the passages are found by the words of the question and the queries, half by meaning: the graph's facts nearest
the question lead to the messages they were read from, and the messages are shown, not the facts. What one search does
not bring, the assistant looks for with `search_messages` (by words, sender, dates and folder, one message at a time) and
`read_messages` (a chat around a moment). Both are `graph-tools/vault_messages.py`, which the readers that write and
check the cards use too.

Which languages to search in is read from the records, never configured (`rawindex.language_groups`). After each
update the index samples up to 3,000 units and groups the words found in many of them by the units they share: one
language's common words fill the same units, so each group is a language. Every pack starts by naming those languages,
each by its most frequent words, and the ones no passage came back in; the assistant, which reads any language, then
searches again in those. There is no language list, no detector and no word list. Scripts written without spaces
between words are indexed letter by letter (East Asian width W or F), so a word inside a run of text is found.

The assistant answers in plain words and names its sources ("your chat with Anna on 3 May 2022"). It never names
tools or engines in an answer.

## What gets into memory

Every source has a feeder job, listed on the app's Memory page with its switch, its feed state, counts and last run:

- Telegram, WhatsApp, Gmail, meetings, location and connectors (`config/jobs.toml`, and each description's `runs`);
- **the diary and notes** (`notes-incremental`): the folders in `config/rules/notes_folders.json`
  (`own_writing_folders` and `default_folders`) every few hours, up to 100 notes per pass, resuming where it
  stopped. It is on by default. A folder another source already feeds is refused, so nothing is fed twice. An
  edited note is fed again.

The raw-text index needs no switch. graph-tools reads the whole vault at start (about 90 s for 19k notes) and then,
every 10 minutes (`RAW_INDEX_EVERY_S`), only the files that changed. The assistant's own chat folders
(`config/rules/own_chat.json`) are never indexed.

## Timeline and profiles

Facts and passages are scattered over thousands of chats and years. A daily job (`memory-consolidate.sh`, 08:20)
gathers them into two kinds of notes in the vault's `Memory Summaries/` folder (docs/VAULT_FORMAT.md):

- **`Timeline.md`**: the owner's life, one section per year: where he lived and worked, moves, trips, official
  matters, relationships, decisions and events;
- **`People/<Name>.md`**: the same for each of the `MEMORY_CONSOLIDATE_PEOPLE` (30) people the graph knows most
  about.

How it works, per unit (one subject in one year):

1. **Evidence, no AI** (`graph-tools/memory_evidence.py`, in the graph-tools image). The subject is the owner's
   `canonical_id` or a person's (see "One identity across sources"), so facts from every chat count. The unit gets
   the facts on that subject dated in that year, with their episodes, and the raw records they came from: for each
   fact, the index unit of its episode's day that matches its words. It also gets the records that name the
   subject (a person's registry names) or what the owner's year is about.
2. **Writing** (`scripts/memory_consolidate.py`). The graph's model writes dated statements in the owner's first
   language, and each statement cites evidence ids. The code checks the answer and does not trust it. It drops a
   statement that has no source, or cites an id that was not in its evidence, or is dated outside its year. Each
   kept statement links to its records (vault path and day). When sources disagree, both versions stay, each with
   its sources.

The job is resumable and stays inside the caps:

- A unit is saved the moment it is written.
- A unit is asked again only when its facts change, or after `MEMORY_CONSOLIDATE_REFRESH_DAYS` (90).
- A run writes at most `MEMORY_CONSOLIDATE_PASS_UNITS` (8) units: the owner first, newest year first.
- On a Claude subscription its calls count toward the feeders' share (`SUBSCRIPTION_FEEDER_SHARE_7D`). The run
  stops when the cap pauses the feeders and goes on after the reset.

`MEMORY_CONSOLIDATE=0` turns it off. The state (`$MYBOT_STATE_DIR/memory-consolidate/state.json`) is private
(0600). The evidence passes through a 0600 temporary file that is removed after the run. A note is replaced only
while it is the one the job wrote (`scripts/owned_notes.py`). If the owner edits a note, it stays as he left it
until he deletes it.

The notes are summaries, not records. `ask` shows their passages as such, and the bot cites the records they link
to. The job never reads its own notes as evidence.

## Past plans

A fact dated ahead of the message that first said it ("we fly to Golvik on the 3rd", said on the 1st) stays
current after its day has passed: the graph never learns that the flight happened. The Memory page counts these
under History. An hourly job (`past-plans.sh`) sorts them:

1. **Candidates, no AI** (`graph-tools/past_plans.py candidates`): facts with no end, not marked fine, dated more
   than a day after their first message, whose day has passed (the last ten years), newest first.
2. **Sorting** (`scripts/past_plans.py`). The graph's model answers per fact: **over** (a plan, trip, meeting,
   deadline or booking: history now), **lasting** (a state that began that day: a new job, a move) or **unsure**.
   Answers for facts it was not given, or with any other verdict, are dropped.
3. **Writing** (`graph-tools/past_plans.py apply`), each write guarded so a fact the owner fixed meanwhile is left
   alone:
   - over: the fact ends on its own day (`invalid_at = valid_at`; `valid_at` kept);
   - lasting: `date_ok = true`, as the owner's "Keep as is" sets, so it is not asked about again;
   - unsure: nothing is written; it is asked again after `PAST_PLANS_UNSURE_DAYS` (30).

Each write records `past_by` (`ai-plan` / `ai-lasting`), `past_why` and `past_checked_at`, so it can be undone with
one query per kind (see the module's docstring). On a Claude subscription its calls count toward the feeders' share
and it stops with them. `PAST_PLANS=0` turns it off; the state (`$MYBOT_STATE_DIR/past-plans/state.json`, 0600)
keeps the unsure facts and the totals.

## Which facts matter

Most of what a memory holds nobody will ever ask about: greetings, links, call logs. An hourly job (`fact-scores.sh`)
gives every fact a score, its `importance`: **1** nobody would ask, **2** passing chatter, **3** a small detail,
**4** plans, belongings, places, work, relations, **5** who someone is to the owner, home, family, job.

1. **Facts with no score, no AI** (`graph-tools/fact_scores.py candidates`): newest first, replaced ones too. A call
   record is 1 at once.
2. **Scoring** (`scripts/score_facts.py`): the graph's model scores 25 facts a call. Each fact has a random id, and a
   score is read by that id only.
3. **Writing** (`graph-tools/fact_scores.py apply`): the score goes on the fact, only while it has none.

`recall`, `ask`, `about`, `relationship` and `people_for` show the facts scored 3 to 5 first. Nothing is deleted or
hidden: facts scored 1 or 2 come after them, one place in five of a search always goes to its best matches whatever
their score, and a fact with no score yet counts as one that matters.

It runs on every installation and has no switch. It scores up to 5,000 facts an hour, so an old memory takes some days
and is searched as before meanwhile. On a Claude subscription its calls count toward the feeders' share and it stops
with them.

## Writing to memory

The assistant saves a fact only together with its source, either the owner's message or a record. It asks first,
with a Save / Edit / Skip card showing the exact text, before saving anything sensitive: residence, health, money,
plans or relationships. These rules are in `openclaw/skills/suslik-memory/SKILL.md`, and they are enforced in code.
Before every write to memory (the graph's `add_memory`), the suslik-cards plugin's `before_tool_call` hook asks the
Suslik gateway (`suslik/src/memory-gate.js`), and the write runs only if the gateway allows it:

- **No source, no write.** A write with no `source_description` is refused.
- **Approved lines go in.** A line goes in if the owner approved it, word for word, on a card in the same chat in
  the last 24 hours. The card counts only if it was answered with its `save` option. If he edited the text before
  tapping Save, his edit is what counts. Each approved line is saved once.
- **Anything else must be judged not sensitive.** The model judges whether the write is sensitive. It is given only
  the category names: residence or citizenship, health, money or taxes, plans, relationships, legal matters. If it
  gives no answer, or no model is configured, the write counts as sensitive and is refused, with a reason telling
  the assistant to ask the owner on a card.
- **Fails closed.** If the gateway cannot be reached, nothing is saved.

An allowed write goes to the graph server (graphiti-mcp), which answers at once and reads the facts out of it in
the background, with the model `GRAPH_MCP_LLM_PROVIDER` names:

| Install | Who reads the facts out of a chat save |
|---|---|
| Anthropic API key | Claude Haiku on the key |
| OpenAI API key | gpt-4o-mini on the key |
| Claude subscription | Claude Haiku on the subscription (`claude-subscription`), no key |
| Claude subscription + the optional OpenAI key | gpt-4o-mini on the key: the saves take nothing from the week and never wait for it |

Embeddings never need a key: the graph's embedder runs on the server (voyage-4-nano), and search reranking is a
passthrough. Each save is written to disk first (`graphiti/memgraph/graphiti_memgraph/pending.py`, the
`graphiti_mcp_pending` volume) and removed once it is in the graph, so a restart loses nothing. On the subscription
a save waits, kept on disk, while the memory jobs' share of the week is used up, past the hard stop (0.95 of the
week), or after a 429. It goes in after the weekly reset, or as soon as the owner raises his cap. A save that fails
for another reason is moved to the volume's `failed/` folder.

## Cost

- **The index and `ask`:** no AI calls. The index is SQLite inside graph-tools.
- **Timeline and profiles:** one call per (subject, year) unit whose facts changed, at most 8 a day by default, on
  the graph's model and inside the feeders' share.
- **The feeders:** they extract with the model the install configures (`GRAPH_LLM_PROVIDER` / `GRAPH_LLM_MODEL`).
  On a Claude subscription they share the owner's weekly limit up to `SUBSCRIPTION_FEEDER_SHARE_7D`, then pause
  until the week resets (`graphiti-feeder/subscription_cap.py`).
- **Chat saves:** a few calls each on the graph server's model (`GRAPH_MCP_LLM_PROVIDER`). On a Claude subscription
  they count toward the same share as the feeders and wait with them.

## Privacy

The raw-text index is a second copy of the vault's text. It lives only in graph-tools' own volume: the directory is
0700 and the file 0600, the service's user only. It is never in the vault, so the vault's snapshots don't take it,
and it is not backed up, because it is rebuilt from the vault. Nothing in graph-tools logs note text. No note text
leaves the server for indexing.

## Checking that it works

- **In CI:** `tests/test_memory_eval.py` runs the real index and `ask` over an invented person's chats, email, diary
  and notes (`tests/memory_eval/`), with 50 questions. A drop below 90% fails. `tests/test_memory_languages.py`
  runs a second invented person whose records are in two other languages, one written without spaces: the
  languages are found from the records and a question asked in one finds its answer in the other.
- **On a fresh install:** `scripts/e2e-install-test.sh` checks three things:
  - graph-tools has built the index;
  - the assistant has the `suslik-memory` skill;
  - the shipped image passes the same invented-data eval.
- **On a real install:** the owner can keep a private eval of his own data on his server, never in this
  repository.

## Known by name

The bot does not have to think of asking when a name of his stands in front of it. A friend's "where can I watch X?"
read from Telegram comes with a line under it: X is his own short film.

- **What is looked at**: his message, and for every tool the bot calls its arguments and its answer.
- **How** (`graph-tools/cards.py`, `Cards.known`): the names of his cards and their `also_called`, whole names only, in
  any case form, Cyrillic or Latin. No model and no search: some 5 ms for a short text, up to about 0.1 s for a very long
  one; at most 24 cards, 100,000 characters.
- **A wrong card is worse than none.** What is a name and what a plain word is read off his own records (how often a
  word is written with a capital there, and in how many notes it stands). A first name counts only when one person in the
  registry has it, or when one card of importance 5 is called so; a full name beats a part; a folder's or an address's
  words are nothing said. What is left out the bot can still ask about.
- **Who puts it there**: the `suslik-cards` plugin, through OpenClaw's tool result middleware and `before_prompt_build`.
  It only adds lines, says they come from his memory, tells a card once in a run, and leaves calls inside Code Mode as
  they are (the bot's program reads those); their names are told under the outer answer.
- **OpenClaw's own `memory_search`** sees neither his chats, mail nor cards. Under its answer stands a line that says so
  and names `ask`.

**His life these days** (`Cards.now`) is in the system part of the prompt at the start of every chat of his: what matters
5, and what matters 4 and began in the last 14 days or is due in the next 7. The people closest to him come first, each
with what else they are called. At most 12,000 characters, and the same bytes all day unless a card changes, so the
prompt cache holds. The gateway keeps the last one and renews it behind the answer; a chat never waits for it, except
for the first after a start (1.2 s at most).

**Only his own chats.** The gateway (`suslik/src/known.js`) answers for a session that is a chat of the owner's. A group,
another person's chat, a scheduled job and a sub-agent get nothing. Anything that fails or is late leaves the answer and
the prompt as they were.

It needs `plugins.entries.suslik-cards.hooks.allowConversationAccess: true` in `openclaw.json`, which
`scripts/render-openclaw.py` sets (`--update` for an installed one; an explicit `false` stays).

## Cards: how things stand in the owner's life

The graph's sentences are written one chat-day at a time, so they mix up who owns what and miss how things ended. Cards
are worked out the other way round: one per real thing (a car, a home, a job, a person), from every chat at once.

- The subjects are not a fixed list. `scripts/memory_subjects.py` shows one reader where the owner writes, a spread of
  what he wrote over the years and every card there is; it names the subjects of his life and gives each card its place.
  Code checks that no card is left out. `--install` puts the result in place and keeps the cards as they were.
- Nobody has to start it: `memory-cards.sh first` looks every hour, and makes the first cards once no more messages are
  coming in (3 hours without growth). When a new source brings far more messages than the cards were made from, it works
  the subjects and cards out again, from the ones there are. A run that stops, also at the weekly cap, goes on later.
- What proves nothing is worked out too (`scripts/memory_sources.py`): an assistant's own messages, and folders of notes
  a machine made up from other notes. `MEMORY_CARDS_SKIP` and `MEMORY_CARDS_MACHINES` can name more.
- For each subject a reader gets two read-only tools over the vault, search and read (`scripts/memory_cards.py`). It
  follows each thing through all the years and saves cards: what it is, now or ended, since, until, how sure, why.
- Code checks that every quoted message is in the file, by that sender, on that day. A card that fails is sent back.
- Every new or changed card is then checked (`scripts/memory_check.py`): a reader who sees only what it says, not why,
  looks it up in the messages. What it finds wrong goes to another reader, who decides who is right and corrects the card.
  `checked` is the day a card passed; a changed card has none until it is checked again.
- `Cards/Answers.md` holds what the owner said when asked.
- `memory-cards.sh` does that daily: every message that is new since the last run goes to one reader with all the cards,
  and it saves only what changed. When something new starts in his life it opens a new subject. The cards as they were stay in `$MYBOT_STATE_DIR/memory-cards/before/`.
- Each card says how much it matters to him, 5 to 1, and the next day it is due. One reader weighs all of them against each
  other from what they show of his life; the daily reader weighs what it changes. The apps list what matters most first,
  and `ask` names what matters and is due within two weeks.
- It runs on the owner's Claude subscription, under the feeders' cap.

`ask` reads `<MEMORY_SUMMARY_DIR>/Cards/*.json` from the vault. With cards there, they come first and the graph's sentences
are left out; without them, nothing changes. A question about one subject names every card of it.
