# Module `proactive`: briefs, promises, nudges

The assistant writes to you first:

| Job | What |
|---|---|
| `proactive-brief` | a morning brief: today's meetings, who each guest is and when you last talked, open promises with them, what is due, and a Health line (sleep, readiness) from a connected Oura or Garmin whose memory is on, if under 36 hours old. At `brief.time` (08:30) in your time zone, or the evening before an early start. Nothing on an empty day (a Health line alone is enough for a brief) |
| `proactive-promises` | finds promises you made in recent private chats and action items of recorded meetings, and tracks them |
| `proactive-nudges` | once a week, up to three people you used to talk to regularly and have gone quiet with |

```
./install module add proactive
./install doctor proactive
```

**State: proven** by the install test, with a stand-in for the model. Needs
`ANTHROPIC_API_KEY` (`PROACTIVE_MODEL`); without a key, or past the daily budget, the jobs
still run and fall back to plain facts ("last chat 2026-03-02").

Without Telegram (no bot token or owner id) the brief and nudges arrive in the Suslik app's Inbox instead,
when module `suslik` is on; with neither, the jobs fail with "nowhere to send".

## Sources

Each section appears only when its source exists; a missing source is skipped, never an error:

| Section | Source | Comes from |
|---|---|---|
| meetings of the day | `data/calendar-upcoming.jsonl` | module `calendar` |
| who a guest is | the people registry; Telegram notes in the vault; WhatsApp messages; the graph | modules `people`, `telegram`, `whatsapp` |
| promises from chats | Telegram notes, WhatsApp messages | modules `telegram`, `whatsapp` |
| promises and digests from recorded meetings | meeting-sync jobs | module `meetings` (not available yet), which also owns the `proactive-digest` job |

With no calendar there is no brief; with no chats there are no promises and no nudges.

Everything is sent to `TELEGRAM_OWNER_ID` only. The text of the chats and meeting summaries
it reads is sent to Anthropic (or to `ANTHROPIC_BASE_URL` if you set one). Each call's
tokens and cost are logged in `openclaw/proactive/llm-usage.jsonl`; `llm_daily_budget_usd`
(default 1) caps the day. You steer it by talking to the bot ("brief at 8", "no nudges").
Every sender has `--dry-run`, which writes the message to a file instead of sending it.

## Checked by the install test

With nothing imported: all three jobs and the meeting digest succeed and send nothing, also
inside the brief's send window. With a synthetic calendar (one meeting today with a known and
an unknown guest), one recorded meeting and one chat: the promise in the chat is extracted
through the configured model endpoint and stored; the brief reaches the owner's chat with the
meeting, the known guest and the model's line about them, and the unknown guest; it is sent
once; the nudges job succeeds; the digest of the recorded meeting renders in a dry run.

**Not checked:** a real model's judgement (the stand-in answers "yes, a promise" to every
candidate), the weekly nudge selection on real history, the evening-before variant.
