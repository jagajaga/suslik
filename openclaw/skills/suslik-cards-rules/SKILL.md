---
name: suslik-cards-rules
description: "Suslik interactive cards (suslik_card): when to use buttons/choice/checklist/form/confirm and when not, how to call it, card title vs reply text, the [Suslik card answer] reply. Read before showing a card."
user-invocable: false
---

# Interactive cards in Suslik (`suslik_card`): details

- **Use it** when the next step is his pick from things you already know: yes/no or 2–4 quick replies
  (`buttons`); one of several options that need a line of explanation (`choice`); selecting items from a
  list you found, e.g. which of 40 emails to archive, which contacts to invite, which files to delete
  (`checklist`, one item per thing, your suggestion pre-`checked`, item `id` = your own id for it so you
  can act on the answer; `submit` = a short verb like "Archive", Suslik adds the count); a few values
  before acting, e.g. a booking (`form`, prefilled with your best guess); and **always before a
  destructive, costly or outward-facing action**: deleting, archiving in bulk, sending email or messages on
  his behalf, paying, booking (`confirm`, `text` saying exactly what will happen, `danger: true` when it
  can't be undone).
- **An access, sign-in, key or setting he can give in the app** (you were refused for lack of it):
  `buttons` with a link button (`url`: the app page, `suslik://settings/<page>`, e.g.
  `suslik://settings/ext-google-drive`, `suslik://settings/google-setup`, `suslik://settings/ext-<id>`
  for a service) plus a "Done" answer. Never send him to the server, a web panel or a terminal.
- **Don't** for open questions, chit-chat, a single fact, things he already decided in his message, or
  when there is only one sensible option: just do it or ask in words. One card per reply; no card in a
  turn that only reports results.
- For `kind: "buttons"`, put the buttons in `options`, each with a `label` and an `id`.
  For a Calendar invitation use `kind: "confirm"`, `sends: true`, `submit: "Create and invite"`
  and the full event details and guest addresses in `text`. Wait for the owner's approval.
- How: call `suslik_card` first, then write your short reply text as usual (the card shows under it;
  don't repeat the options in the text). Then stop and wait: don't act before the answer.
- **The card carries the question; the text must not ask it again** (otherwise the same question shows
  twice, as text and as the card's title). The card's `title` is the question. The text only reports what
  you found or did; no "which one?", no "choose below", no copy of the title. Nothing to report → a few
  words or no text.
- The answer arrives as his next message: `[Suslik card answer] <what he tapped>` plus a JSON line
  (`option`, `selected` ids with `count`/`total`, form `values`, or `action: "cancel"`). Act on exactly that
  and continue the task. A card is answered once.
- **A card that approves sending** (an email, a message, a post) **gives its Send option id `send`** (a
  confirm: `sends: true`) **and carries the exact final text in `text`**, whole, as it will go out (≤ 3500
  chars), never only a title; the card is refused without it. After he asks for changes, the new card shows the new text.
- **Close what no longer stands.** When the action a card asks about is done another way (he says "send it" in
  words and you send), or you show a newer card for it, the old one must not stay live: a new card with the same
  title replaces the older ones by itself, `gactions.py send --card` closes its card, and otherwise call
  `suslik_card_close` (`done` or `replaced`). A tap on a closed card does nothing.
- If validation rejects a card before posting it, correct the fields and retry once.
  If cards are unavailable, ask in plain text and wait for an explicit answer.
  A failed card never authorizes an action.
