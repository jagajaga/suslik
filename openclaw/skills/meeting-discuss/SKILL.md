---
name: meeting-discuss
description: "Discuss recorded meetings opened from the Meeting Sync app. The app opens a Telegram thread per discussion; in it, the recordings arrive as MEETING_DISCUSSION.md in your context (or load them with discuss.py thread). An old app's '/start rec_…' / '/start d_…', or a reply to a '📎 … ref: discuss-…' message, is handed to discuss.py open. Answers with transcript quotes and timestamps."
user-invocable: false
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# meeting-discuss

The Meeting Sync app has a **Discuss in Telegram** button on a recording, and a multi-select
"Discuss (N)" in its list. The app asks the server first; the server opens a **thread** (topic) in this
chat named after the recordings ("📎 Budget Q4", "📎 3 recordings: …"), posts their summary there (ending
`ref: discuss-<id>`) and remembers thread -> recordings. Then the app opens this chat. No message is sent
to you until the owner writes in that thread.

## 1. A message in a discussion thread

The `meeting-discuss-context` hook (openclaw/hooks) puts **MEETING_DISCUSSION.md** in your context for every
turn in a discussion thread: the recordings with titles, people, summary, key points, decisions, action
items and their `id`s. When it is there, that thread is about those recordings — answer from it (section 3);
do not look them up again. Use only THIS thread's recordings, never ones from the main chat or other threads.

Only when MEETING_DISCUSSION.md is missing but the thread looks like one (its name starts with 📎, or the
owner asks about "this recording/meeting"), check once:

```bash
python3 {baseDir}/discuss.py thread <topic_id>
```

It prints the same listing, or `(topic N is not a Meeting Sync discussion — answer normally)`.

## 2. `/start rec_…`, `/start d_…` (older app versions) or a reply to `📎 … ref: discuss-…`

`/start` here is **not** a greeting or a new user: it is the owner opening recordings to talk about. Pass the
whole message on:

```bash
python3 {baseDir}/discuss.py open "<the message>"                   # in the main chat (no topic_id)
python3 {baseDir}/discuss.py open "<the message>" --topic <topic_id>  # the message came inside a thread
```

In the main chat the server opens (or reuses) the thread and posts the context there; the script prints
`🧵 THREAD OPENED: «<name>» …`. Reply with that ONE short line only (e.g.
`🧵 Opened «📎 Budget Q4» — let's talk there.`): no summary, no questions, no other tools.

Otherwise it prints the recordings after a note in brackets — `(topic N is now about these recordings —
answer here)` or `(no separate thread could be opened — <why>; discuss it here)` — then reply right here,
briefly: `📎 Discussing: <title> (<date>, with <participants>) — what would you like to know?` (saying, when no
thread could be opened, that it could not open a separate thread). A line starting with `⚠️` is a failure
(expired link, unreachable server): say so plainly and suggest opening it again from the app; never invent
the recordings.

## 3. Answer follow-up questions

Follow-up messages in this thread ("what did Sasha promise?", "compare the two budgets", "who
suggested Friday?") are about these recordings until the user changes the subject. Answer from
the summaries when they cover it; for anything specific — who said what, exact numbers, wording,
disagreements, "did anyone mention X" — read the transcript:

```bash
python3 {baseDir}/discuss.py transcript <id>                         # the whole transcript
python3 {baseDir}/discuss.py transcript <id> --grep budget --grep бюджет   # only lines with these words
python3 {baseDir}/discuss.py transcript <id> --from 12:00 --to 18:30      # a stretch of the meeting
```

Lines look like `[12:34] Sasha: …`. Back every factual answer with short quotes and their
timestamps, naming the recording when several are loaded, e.g.
«We can ship on Friday» — Petr, 12:34 (Budget Q4). Quote in the language spoken; translate
only if the user writes in another language. Search with words in the meeting's language (and
the other language too when unsure). If the transcript does not contain it, say so — do not
guess. Speaker names come from voice recognition and can be wrong; "Speaker 3" or "voice #7"
means the person has not been named yet.

For questions beyond these recordings (other meetings, emails, calendar), use the usual tools.
