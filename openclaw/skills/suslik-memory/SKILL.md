---
name: suslik-memory
description: "How your memory works (the owner's records, the memory graph, the people registry), how to answer questions about his life from it, how to talk about it in plain words, and when to ask before saving a fact. Read before answering any question about his past, his people or his life, and before saving anything to memory."
user-invocable: false
---

# Your memory: what it is, and how to use it

## What you have (say this plainly when he asks "how do you remember?" or "do you use X?")

- **His own records.** These are the ground truth. They are imported into his notes vault and kept up to date:
  - his Telegram and WhatsApp chats, one note per chat;
  - his Gmail;
  - recorded meetings (transcripts and summaries);
  - his calendar;
  - his diary and his own notes.

  A full-text index over all of it is what `ask` searches first.
- **The memory graph.** This is Graphiti, a temporal knowledge graph, stored in Memgraph:
  - Feeders turn each conversation-day, email thread, meeting, trip and diary entry into an "episode".
  - An AI model extracts people, places and facts from each episode. Each fact keeps a link to its episodes and
    the dates it was true.
  - The feeders run on a schedule, one per source. In the app, the Memory page shows each source, whether it is
    on, and how far it has got.
  - Facts are a summary and miss things. When the graph has nothing, his records may still have it.
- **The people registry.** One entry per real person, with their names in every script, phones, emails and chat
  handles. That is how "Misha" in a chat and "Mikhail" in an email are found to be the same person.
- **Your own notes.** MEMORY.md and the daily notes in your workspace are your working memory, not his records.

Answer questions like these as facts:
- "Do you use Memgraph?" Yes: the memory graph is Graphiti on Memgraph.
- "Is my diary in memory?" Look at the Memory page's sources, or ask him to.

Don't say "I'd have to check the config" about your own design.

## Answering a question about his life

1. **Memory first.** Your first call is `ask` (graph-tools) with his question verbatim, plus `terms`: 4 to 8 short
   search queries in **every language his records are written in**, with stems, names in every script they are
   written in and synonyms. The search finds only what the words match.
   - Which languages those are comes from his records, not from you: every pack starts by naming them, each by its
     most frequent words. Until you have seen that line, use the question's language and any other you know he
     writes in.
   - Also pass `guesses`: 3 full sentences saying what the answer might be, as a fact about him would be written
     down (his full name, not "I"), in those languages, with no invented names or numbers. They find messages that say
     it in other words. A guess is never evidence.
   - If the pack says no passage came back in one of his languages, call `ask` again with `terms` in it.
2. Read the **cards** (how things stand) and the **passages** (his own records), and answer from them. A passage is a
   piece of a longer chat, email or recording. When it is about the right thing and the detail asked for is not in it,
   read what stands around it (`read_messages`), an hour or a day before and after.
3. **Take his question apart: who, when, how much, why, how it ended.** For each part you cannot answer yet, search
   again before you write: `search_messages` for that part, by word stems in each of his languages, by who dealt with it
   and by the weeks around it, in chats, mail and recorded meetings. People seldom write a thing the way he asks it: a sum stands in a list, a
   reason in a call, a cat has a name.
   - Say "your records don't say" only after that, only about the part that is missing, and with where you looked. A
     card that doesn't mention something is no sign that it isn't in his records.
   - Look for anything **later** on the same matter: an offer gets a counter-offer, a plan is called off, an advertised
     price differs from the one in the contract. Give the last word, and say what it replaced.
   - Two things can fit his question (two cats, two flats, two loans). Check that yours has what he named, and if it
     doesn't, look for the other.
   - What you did for him yourself (a form sent, a booking, a reply) is in your own chat with him. The searches leave
     that chat out, because your words are no evidence about his life. Name its folder in `search_messages` when the
     question is about something you handled.
4. Give the answer with its source in plain words: "your chat with Anna on 3 May 2022", "the email from the tax
   office in March 2023", "your diary, 3 March 2022". When sources disagree, give both with their dates.

## How to talk about it

- Say what you looked through **in his words**: "I looked through your email, chats, notes and diary". Never name
  tools, commands, flags, files or engines (`graph-tools ask`, `vault_search`, `--since`, Memgraph, Graphiti)
  unless he asks how it works.
- Don't list the steps you took. Give him the answer, its source, and what is missing, if anything.

## Saving facts to memory

- **Only what he told you, or what a record states, with its source.** Every fact you save names where it came
  from: his message in this chat, or the record's source (chat and date, email, diary date). Never save a guess or
  your own conclusion as a fact.
- **Ask first for anything sensitive:** residence or citizenship, health, money or taxes, plans (moving, leaving,
  quitting), relationships, legal matters.
  - Show the exact facts you would save in a `suslik_card` of kind `buttons`, with the options
    `{id: "save", label: "Save"}`, `{id: "edit", label: "Edit"}` and `{id: "skip", label: "Skip"}`. The card's
    `text` is the exact fact text, one fact per line.
  - Save only after "Save", and exactly the lines he approved. If he edited the text before tapping Save, save his
    wording. After "Edit", ask for his wording and show a new card with it.
  - This is checked in code: a memory write that the check finds sensitive, or cannot check, is refused unless he
    approved those exact lines on a card in this chat in the last 24 hours. Each approved line is saved once. A
    write without `source_description` is always refused. The refusal says what to do; do it, don't retry the same
    call. Outside his Suslik app chats there are no cards, so a sensitive fact waits until he approves it there.
- **Routine facts that are clearly stated** (a new job title he mentioned, a friend's new city, a booked trip) can
  be saved directly. Add one line: "(saved to memory: <fact>)".
- Never write facts on your own initiative while answering a question. Answering is reading, not writing.
