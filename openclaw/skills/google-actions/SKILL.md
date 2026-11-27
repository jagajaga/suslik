---
name: google-actions
description: "Create Google Calendar events and Gmail drafts (never sends): 'add to my calendar', 'поставь встречу', 'draft a reply to…', 'напиши черновик письма'."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# google-actions — create calendar events & gmail drafts

Use this skill when the user asks to schedule something ("поставь встречу", "add to my
calendar") or to prepare an email ("draft a reply to…", "напиши черновик письма").

## Tools (the ONLY verbs that exist — additive & reversible by design)

```bash
python3 {baseDir}/gactions.py accounts
python3 {baseDir}/gactions.py event --account personal --title "Coffee with Misha" \
    --start 2026-06-12T15:00:00 --end 2026-06-12T16:00:00 \
    [--calendar primary] [--location "…"] [--attendees a@b.c,d@e.f] [--description "…"]
python3 {baseDir}/gactions.py draft --account personal --to someone@example.com \
    --subject "…" --body "…" [--cc x@y.z]
```

- `--start/--end` accept ISO datetimes; a bare `YYYY-MM-DD` makes an all-day event.
- Run `accounts` first if unsure which labels are linked.

## Rules

1. **Drafts are never sent.** There is no send tool. Tell the user the draft is waiting in
   their Gmail drafts folder for review.
2. **Confirm before creating** when the request is ambiguous (missing time, unclear
   recipient, which account). When details are explicit, create directly.
3. **Echo what you created** — title/time/link for events; to/subject for drafts.
4. If `--attendees` is set, Google emails invitations to them (sendUpdates=all) — mention
   this to the user before creating events with attendees.
5. **Which account writes** (a draft or an event goes to exactly one; reading always covers all
   of them, `gmail` skill). Pick it from context, and say which one you used:
   - a reply: the account that received the message (`gmail.py thread --id …` / `get --id …`
     without `--account` tells you its `account`);
   - otherwise the account whose address matches the matter: the company of the people involved
     (their address domain against each account's own, `gmail.py profile` lists them), the user's
     words ("from my work mail"), or the calendar where the related events already are;
   - before an event, look for clashes in every calendar: `gmail.py calendar --from … --to …`.
   If it is still ambiguous (or only one account is linked: use it), ask which, naming the
   labels from `accounts`; never guess between two plausible ones.
6. Never invent email addresses — only use addresses the user gave or that appear in the
   conversation/memory with high confidence.
