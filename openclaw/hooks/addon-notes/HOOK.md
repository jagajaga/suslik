---
name: addon-notes
description: "Tell the assistant, in every chat, what the owner's add-ons keep in the vault"
metadata:
  { "openclaw": { "emoji": "🧩", "events": ["agent:bootstrap"] } }
---

# addon-notes

An add-on the owner approved keeps notes in his vault that answer questions. The assistant has to know that without
being told in the chat and without looking for a skill first. Suslik's connector service writes `addon-notes.md` in the
assistant's home (scripts/connectors_registry.py `write_addon_notes`): one line for each add-on that is on, with its
folder and the text its description gives (`addon.notes`). On `agent:bootstrap` this hook puts that text first among
the bootstrap files, so it is in the prompt of every turn.

- An add-on that is paused or removed is gone from the file at once, and so from the next turn. No add-on on: no file,
  and the hook adds nothing.
- Group chats and channels are skipped: other people read the answers there.
- On in the config Suslik renders (openclaw.template.json, `hooks.internal.entries.addon-notes.enabled`); a release
  adds it to an existing openclaw.json once, and `false` there keeps it off.
