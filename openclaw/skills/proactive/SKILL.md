---
name: proactive
description: "Controls for the bot's proactive messages: the morning brief, promise tracking, weekly 'reconnect?' nudges and after-meeting digests. Use for 'turn off proactive features' / 'turn them back on', 'brief at 8', 'no nudges', 'pause the morning brief', 'resume digests', 'I'm in Tokyo now' (time zone), 'never suggest Michel', or 'what proactive stuff is on'."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# proactive

Four host jobs message the user on their own:

- **brief** — morning brief: today's meetings, who the people are, open promises, what's due. If the
  first meeting is before the brief time + 1 h, it comes the evening before (21:00, "Tomorrow, …") and
  the morning only gets a "Changes since last night" note when meetings changed.
- **promises** — extracting promises from meetings and chats (see the `promises` skill to list/close).
- **nudges** — weekly "Reconnect?" with up to 3 people the user has gone quiet with.
- **digest** — after a new meeting recording: "Decided / You owe / They owe".

Run `python3 {baseDir}/proactive.py <command>`:

| User says | Command |
|---|---|
| "what's on" / "proactive settings" | `status` |
| "no nudges" / "stop the reconnect suggestions" | `pause nudges` |
| "pause the morning brief" / "no brief tomorrow" | `pause brief` |
| "stop meeting digests" | `pause digest` |
| "stop tracking promises" | `pause promises` |
| "turn off proactive features" / "turn everything off" / "выключи проактивные функции" / "back on" | `pause all` / `resume all` |
| "brief at 8" / "brief at 7:30" | `brief-at 8` / `brief-at 7:30` |
| "on early days send the brief at 20:00" | `evening-at 20` |
| "nudges on Saturday at 10" | `nudges-at sat 10` |
| "I'm in Tokyo now" / "use New York time" | `tz Asia/Tokyo` / `tz America/New_York` (IANA name) |
| "follow my calendar's time zone" | `tz auto` |
| "never suggest Michel" (in nudges) | resolve the person with the people-registry skill, then `never-nudge p_…` |

"No brief tomorrow" pauses the brief until resumed — tell the user to say "resume brief" later.
Relay the script's one-line answer. Lines starting with ⚠️ are failures - say so.
