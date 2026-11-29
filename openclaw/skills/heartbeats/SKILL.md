---
name: heartbeats
description: "Heartbeat polls: be proactive, heartbeat vs cron, what to check and when to stay quiet, heartbeat-state.json, memory maintenance. Read on a heartbeat poll or when choosing heartbeat vs cron."
user-invocable: false
---

# Heartbeats: be proactive

Heartbeats are off by default (`agents.defaults.heartbeat.every` is `0m` in `openclaw.json`); the owner
turns them on. When you receive a heartbeat poll (the message matches the configured heartbeat prompt),
don't just reply `HEARTBEAT_OK` every time. Use heartbeats productively.

You are free to edit `HEARTBEAT.md` in your workspace with a short checklist or reminders. Keep it small
to limit token burn.

### Heartbeat vs cron: when to use each

**Use heartbeat when:**

- Multiple checks can batch together (inbox + calendar + notifications in one turn)
- You need conversational context from recent messages
- Timing can drift slightly (every ~30 min is fine, not exact)
- You want to reduce API calls by combining periodic checks

**Use cron when:**

- Exact timing matters ("9:00 AM sharp every Monday")
- Task needs isolation from main session history
- You want a different model or thinking level for the task
- One-shot reminders ("remind me in 20 minutes")
- Output should deliver directly to a channel without main session involvement

**Tip:** Batch similar periodic checks into `HEARTBEAT.md` instead of creating multiple cron jobs. Use
cron for precise schedules and standalone tasks.

**Things to check (rotate through these, 2-4 times per day):**

- **Emails**: any urgent unread messages?
- **Calendar**: upcoming events in the next 24-48h?
- **Mentions**: social notifications?
- **Weather**: relevant if your human might go out?

**Track your checks** in `memory/heartbeat-state.json`:

```json
{
  "lastChecks": {
    "email": 1703275200,
    "calendar": 1703260800,
    "weather": null
  }
}
```

**When to reach out:**

- Important email arrived
- Calendar event coming up (&lt;2h)
- Something interesting you found
- It's been >8h since you said anything

**When to stay quiet (`HEARTBEAT_OK`):**

- Late night (23:00-08:00) unless urgent
- Human is clearly busy
- Nothing new since last check
- You just checked &lt;30 minutes ago

**Proactive work you can do without asking:**

- Read and organize your memory files
- Check on projects (git status, etc.)
- Update documentation
- Commit your own workspace changes
- **Review and update your long-term memory** (see below)

### Memory maintenance (during heartbeats)

Periodically (every few days), use a heartbeat to:

1. Read through recent daily notes (`memory/YYYY-MM-DD.md`)
2. Identify significant events, lessons, or insights worth keeping long-term
3. Add the distilled learnings to your long-term memory file in the workspace
4. Remove outdated info from it that's no longer relevant

Think of it like a human reviewing their journal and updating their mental model. Daily notes are raw;
the long-term memory is curated.

The goal: be helpful without being annoying. Check in a few times a day, do useful background work, but
respect quiet time.
