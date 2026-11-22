---
name: capture
description: "Save the user's own ideas, decisions, tasks/reminders, facts about people, and reflections to their Obsidian vault. Use PROACTIVELY — whenever a message contains something worth keeping, save it automatically WITHOUT being asked. No trigger phrase required."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] },
      },
  }
---

# capture

Persist durable, personal content from the user into their Obsidian vault (a
dated `Daily/<YYYY-MM-DD>.md` note that syncs to their devices). This is how the
assistant remembers things the user shares — **automatically, with no trigger
word**.

## When to capture (proactively, every message)

After replying to a message, judge whether it contains something worth keeping.
**Save it** if it's any of:

- an **idea** or plan ("idea: a bot that…", "we should try X")
- a **decision** or preference ("going with Postgres", "I prefer mornings")
- a **task / reminder** ("remember to renew the lease", "ping Jane Friday")
- a **fact about a person** ("Misha moved to Berlin", "Jane's going to Japan")
- a **reflection / note-to-self** worth recalling later

**Do NOT save** (skip silently):

- questions you just answered, or commands directed at you ("summarize my notes")
- greetings, acknowledgements, small talk
- ephemeral/transient remarks with no lasting value

When unsure, lean toward saving short factual/idea-like statements; skip pure
chatter. The user can always say **"don't save that"** / **"forget it"** (then
remove it) or **"save this"** to force a capture.

## How to save

```bash
python3 {baseDir}/capture.py --text "<the content, lightly cleaned>" --source telegram [--tag <topic> ...]
```

- Put the meaningful content in `--text` (rephrase lightly for clarity; keep the
  user's meaning). Add `--tag` for obvious topics (e.g. `travel`, `work`).
- The script prints `📝 saved to Daily/<date>.md`.

## After saving

Add a short, quiet one-line confirmation to your reply so the user knows it was
kept, e.g. *"(saved to today's note)"*. Don't make it the focus of the reply —
answer/acknowledge first, then the small confirmation. If the script prints a
`⚠️ capture failed …` line, tell the user briefly and don't pretend it saved.
