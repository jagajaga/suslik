# Module `meetings`: recordings into meeting notes

The meetings server is Suslik's: it lives in the Suslik server repository
(suslik-gateway, directory `meetings/`, with its own
README, tests and deployment files). It receives recordings from a recorder app, transcribes them with
speaker separation (ElevenLabs Scribe), summarises them (Anthropic), writes notes into
`vault/Real Meetings/`, and the assistant sends a digest. Jobs: `meetings-incremental` (notes into the
graph), `proactive-digest`.

**State: experimental.** The server's own tests run in Suslik's CI. The install test never runs the
module: transcription needs real ElevenLabs and Anthropic keys and a recorder app.
Not checked on a new installation: an upload going all the way into a note.

```
git clone <suslik-gateway repository> ../suslik-gateway   # the server's code, next to this checkout
./install secret UPLOAD_TOKEN          # a long random string the recorder sends as its Bearer token
./install secret ELEVENLABS_API_KEY
./install secret ANTHROPIC_API_KEY
./install module add meetings          # builds the image from ../suslik-gateway/meetings/server
./install doctor meetings
```

The service `meeting-sync` in `stack/compose.yml` is built from `meetings/server` of that checkout
(`MEETINGS_SERVER_DIR` in `config/instance.env` names another one; `MEETING_SYNC_IMAGE` runs an image of
your own instead). The proxy serves it at `meetings.DOMAIN`; point the recorder (the Suslik Android app)
at that address with `UPLOAD_TOKEN`. Speaker recognition needs the speaker models in
`$MEETING_SYNC_DATA/models` (suslik-gateway `NOTICE` and `meetings/deploy/models.sha256`); without them
voices are not recognised and the rest works.

The author's host runs the same server from a suslik-gateway checkout, next to the older layout:
`MEETING_SYNC_HOME=~/meeting-sync-deploy meetings/deploy/deploy.sh` (meetings/README.md there).

Without the server: any Markdown note placed in `vault/Real Meetings/` in the format of
docs/VAULT_FORMAT.md is picked up by the meetings feeder. If you have your own transcription
tool, write its output there and run:

```
scripts/stack run --rm meetings-feeder
```

## Talking about recordings in the chat (skill `meeting-discuss`)

The recorder app has a "Discuss in Telegram" button (one recording,
or several picked together). It opens the bot chat with a start link, so Telegram sends the bot
`/start rec_<recording>` or `/start d_<handle>`. OpenClaw has no `/start` command of its own, and
the message reaches the agent as written. The `meeting-discuss` skill
(`openclaw/skills/meeting-discuss/discuss.py`, Python standard library) resolves it with
`GET /v1/discussions/<payload>` on meeting-sync: titles, dates, participants, summaries, decisions
and action items. It then reads transcripts on demand (`GET /v1/recordings/<id>/detail`), so answers
quote lines with their timestamps. A handle for several recordings expires after 7 days.
When a link cannot be used, meeting-sync can post a message ending `ref: discuss-<handle>`, and a
reply to that message starts the same conversation. The skill uses the address
(`MEETING_SYNC_URL`) and token file that `meeting-voices` uses, so it needs nothing new to set up.

