---
name: promises
description: "The user's promises tracker: what they said they'd do (from recorded meetings and their own Telegram/WhatsApp messages) and what others owe them. Use for 'what did I promise', 'what do I owe Alan', replies like 'done 12' / 'drop 12' to the morning brief or a meeting digest, and 'remind me I promised X'."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# promises

Host jobs extract commitments into a small database: from recorded meetings (action items) and from
the user's own recent chat messages ("I'll send…", "пришлю…"). Each promise has a number (`#12`), a
direction (the user owes it, or someone owes the user), an optional due date and a source (meeting
note or chat). The morning brief, meeting digests and this skill all show the same numbers.

Run `python3 {baseDir}/promises.py <command>`:

| User says | Command |
|---|---|
| "what did I promise" / "my promises" | `list` |
| "what do people owe me" / "what am I waiting on" | `list --theirs` |
| "everything open" | `list --all` |
| "what do I owe Alan" / "promises with Avi" | `with "Alan"` (a person id `p_…` also works) |
| "done 12" / "12 done" / "sent it, #12" | `done 12` (several: `done 12 14`) |
| "drop 12" / "12 isn't a promise" / "forget 12" | `drop 12` |
| "undo, 12 is still open" | `reopen 12` |
| "12 is due Friday" | `due 12 2026-10-16` (convert to YYYY-MM-DD yourself) / `due 12 none` |
| "remind me I promised Ira the deck by Friday" | `add "Send Ira the deck" --to "Ira" --due 2026-10-16` |
| "Mark promised to send the roadmap" | `add "Send the roadmap" --to "Mark" --theirs` |
| "details on 12" | `show 12` |

When the user replies to a brief or digest with bare numbers ("done 3, 5; drop 7"), run one command
per verb. Relay the script's lines briefly. Lines starting with ⚠️ are failures - say so. If `with`
or `--to` reports several matching people, ask which one and pass the `p_…` id.

Never create Google Tasks or calendar events from promises unless the user explicitly asks.
