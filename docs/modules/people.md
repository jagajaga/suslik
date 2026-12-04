# Module `people`: the people registry

Core already keeps a registry of the people in your data (`openclaw/people-registry/people.db`)
and links graph entities to it twice a day (`link-people`). This module adds two jobs:

| Job | What |
|---|---|
| `people-digest` (three times a day) | refreshes the registry from every source that exists, then sends you a short Telegram message with up to five "same person?" questions about records that share a name but no identifier |
| `people-notes` (every 10 min) | writes and updates one note per person under `vault/People/` |

```
./install module add people
./install doctor people
```

**State: proven** by the install test. It needs no key and no sign-in.

## Sources

The registry is seeded from whatever is there; a source that does not exist is skipped:

| Source | File | Comes from |
|---|---|---|
| Telegram roster | `roster/roster.json` in the state directory (the people panel curates it) | module `telegram` |
| Google Contacts | `data/contacts.json` | module `calendar` |
| Calendar guests | `data/calendar-events.jsonl` | module `calendar` |
| WhatsApp phone names | `whatsapp-importer/data/google-contacts.json` | module `whatsapp` |
| Named voices | the meeting-sync voice bank | module `meetings` |

With none of them the registry holds only you, both jobs succeed, and nothing is sent.
You answer the questions by replying to the bot ("q12 same, q13 different"); the assistant's
`people-registry` skill applies the answer. Curate identities in the people panel
(`/secure/people_merge/`, module `auth`). Note format: docs/VAULT_FORMAT.md.

A record that is not a person (a bot, a channel, a group, junk) is marked as such: "Not a person"
on it in the apps' Memory → data problems, or `people.py not-person <who> [bot|channel|group|junk]`
through the assistant. It then leaves every list of people, the graphs and their circles, the
links `link-people` writes, the "reconnect?" suggestions and the assistant's lookups, and a
re-import finds the marked record (by its identifiers, or a contact's name) instead of making a
new person. `people.py not-people` lists them; `people.py person <who>` undoes one.

## Checked by the install test

With nothing imported: both jobs succeed and send nothing. With a synthetic roster and
contacts holding the same full name under two unrelated identifiers: one "same person?"
question reaches the owner's chat (a stand-in for the Bot API records it), it is not asked
again on the next run, and notes for the owner and both records are written to
`vault/People/` with a link to the Telegram chat. `./install doctor people` reports each
job's last result.

**Not checked:** your reply being applied by the assistant (the model stand-in makes no tool
calls), merging in the panel.
