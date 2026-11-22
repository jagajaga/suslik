---
name: meeting-discuss-context
description: "Load the Meeting Sync recordings of a discussion thread into every turn in that thread"
metadata:
  { "openclaw": { "emoji": "📎", "events": ["agent:bootstrap"], "requires": { "bins": ["python3"] } } }
---

# meeting-discuss-context

"Discuss in Telegram" in the Meeting Sync app makes the server open a thread (topic) in the owner's bot chat,
named after the recording(s), and remember thread -> recordings. This hook makes the bot's answers in that
thread deterministic: on `agent:bootstrap` for a session `agent:<id>:main:thread:<chat>:<topic>` it runs
`skills/meeting-discuss/discuss.py context <topic>` (`GET /v1/discussions/threads/<topic>`) and, when the topic
is a discussion, puts a `MEETING_DISCUSSION` context file (the recordings: titles, people, summaries, decisions, ids for
`discuss.py transcript`) first among the bootstrap files. The model does not have to decide to look it up.

- Suslik: "Discuss" in the Suslik app's Meetings opens a Suslik chat whose session is
  `agent:<id>:suslik:meeting:<topic>` (suslik-gateway binds the topic to the recordings in meeting-sync); the
  same lookup and context file apply.
- Other sessions (main chat, groups, cron, subagents) are skipped without any call.
- Answers are cached per topic: 5 minutes for a discussion, 1 minute for an ordinary topic; a failed lookup is
  not cached and injects nothing (the `meeting-discuss` rule in the workspace agent rules, `discuss.py thread`, is the fallback).
- Enable on the gateway host: `openclaw hooks enable meeting-discuss-context` (writes
  `hooks.internal.entries.meeting-discuss-context.enabled: true`); restart the gateway after editing this code.
- Check: `openclaw agent --session-key agent:main:main:thread:<chat>:<bound topic> -m "what is this thread about?"`.
