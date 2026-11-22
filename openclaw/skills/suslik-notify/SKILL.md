---
name: suslik-notify
description: "Send the owner a notification in the Suslik app (its Inbox and a phone notification), for things he did not just ask about in this chat: a reminder you set, a finished background job, a heads-up you noticed. Not for answering the current message — reply in the chat for that."
user-invocable: false
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# suslik-notify

Suslik is the owner's own messenger app. Besides its chats it has an **Inbox**: notifications from you that
are not a reply to anything. Each one shows on his phone; tapping it opens what it points at (a meeting, a
person, a note, a chat), or, when it points at nothing, a new Suslik chat that starts with your notification,
where his reply comes to you with the notification as context.

## When to use it — and when not

Use it when you have something for the owner **on your own initiative**, outside the conversation he is having:

- a reminder he asked for earlier ("remind me at 9" → at 9, send it);
- a background job finished (a long search, an import, a summary that was being prepared);
- something you noticed that needs him (a deadline today, a failed booking, a promise falling due).

Do **not** use it to answer the message you are replying to: just reply in the chat — he is already there,
in Telegram or in Suslik. Never send the same thing to both the chat and the inbox.

The existing proactive jobs (morning brief, digests, nudges, promises) keep going to Telegram as before;
do not re-send them here unless the owner asks for that.

## Sending

```bash
python3 {baseDir}/notify.py --title "<short headline>" [--body "<markdown details>" | --body-file <file>] \
  [--target <link>] [--action id=Label] [--priority high] [--kind <word>] [--dedupe <key>] [--expires-in-min N] \
  [--card '<suslik_card JSON>' | --card-file <file>] [--open-chat [--chat-title "<title>"] [--chat-emoji 📥]]
```

- `--title`: one line, ≤ 200 characters, says what it is ("Flight LH123 check-in is open").
- `--body`: optional details in markdown; keep it short — the notification shows the first lines.
- `--target`: what tapping opens. `suslik://meeting/<recording id>`, `suslik://person/<p_… id>`,
  `suslik://note/<vault path>`, `suslik://chat/<suslik chat id>`, or an `https://` URL. Leave it out when the
  owner should simply be able to answer you: he then gets a fresh chat seeded with this notification.
- `--action id=Label` (up to 3): buttons on the notification, e.g. `--action snooze=Snooze 1h --action done=Done`.
  A tap reaches you in that seeded chat as `[action: Snooze 1h]`; act on it there.
- `--priority high` only when it cannot wait (it may ring); default is normal.
- `--kind`: a lowercase word for grouping (`reminder`, `meeting`, `travel`, `info`).
- `--dedupe <key>`: a stable key for "the same news" (`checkin-LH123-2026-11-02`); re-sending with the same
  key within a day does nothing. Use it for anything a job might send twice.
- `--expires-in-min N`: drop it from the inbox after N minutes when it stops mattering.
- `--body-file <file>`: the body from a file (long digests; same 20 000-character limit).
- `--card` / `--card-file`: an **interactive card** shown under the notification in its chat — exactly the
  `suslik_card` shape (`kind` buttons | choice | checklist | form | confirm, `title`, `text`, `options` / `items` /
  `fields`, `submit`, …; checklist ≤ 90 items, labels ≤ 128, details ≤ 200, meta ≤ 24, ids `[A-Za-z0-9._:@-]`).
  Use it when the notification asks him to decide something: a checklist of emails to answer, a yes/no, a short
  form. His tap reaches you in that chat as `[Suslik card answer] …` + a JSON line (`selected` ids, `option`,
  `values`), together with the notification and the card's items as context — act on exactly that, as for any card.
- `--open-chat`: make the notification's chat **now** (it appears in his chat list on every device at once,
  unread, with the card already in it; the Inbox item opens it) instead of when he taps the notification. For
  things that should be their own conversation (the morning inbox digest). `--chat-title` (≤ 80 chars, default the
  notification's title) and `--chat-emoji` (one emoji, its avatar). Not together with `--target`.

The script prints one line. `✅ sent (id …)` / `✅ already sent (id …)`: done (with a chat:
`… chat <chatId> session <sessionKey>` — a job that wants to add another card there later posts it to
`http://suslik-gateway:8002/internal/cards` with `{"chatId": <chatId>, "card": {…}}` and the same token) — do not also message the chat
unless you are in a conversation where saying "sent" helps. `⚠️ …`: it failed (too many notifications in a
short time, Suslik unreachable): bundle them, or tell the owner in the chat instead.

A refused card (`⚠️ Suslik refused the notification (400: <what is wrong>)`) sends nothing: fix the card and send
again. Limits: about 6 a minute and 40 an hour. Bundle several small things into one notification.
