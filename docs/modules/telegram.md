# Module `telegram`: your Telegram history

Every day at noon (`OWNER_TZ`) the backup exports new messages of your private chats and the
groups you pick, renders them as notes under `vault/Telegram/`, moves media into the
encrypted store (module `media`, switched on with this one), and an hour later the feeder
adds the new messages to the knowledge graph.

**State: experimental.** Rendering, media and the vault are proven by the install test from
a synthetic export. The sign-in and the export from Telegram need a real account, and the
test never ran them.

This is **your account**, not the bot: the backup tool signs in as you, as a linked desktop
device, with read access to everything you can read.

```
./install module add telegram
./install module login telegram      # shows a QR code: Telegram > Settings > Devices > Link Desktop Device
./install doctor telegram
docker exec <project>-scheduler-1 python3 stack/scheduler/scheduler.py --once telegram-backup
```

The last line runs it once by hand; do that after signing in, and read
`TELEGRAM_BACKUP_DIR/logs/`. The first run on an old account takes long. Choose groups and
channels with `scripts/stack run --rm telegram-backup bin/pick-chats.sh` (private chats are
always included).

## What runs where

The job starts the run-on-demand `telegram-backup` container (the export tool `tdl`, rclone,
the renderer). It mounts its data home, the vault and the media store, and has the internet;
no secrets file, no Docker.

| Mode | When | Effect |
|---|---|---|
| media on | module `media` is on (the default) | media is downloaded, encrypted into the store and removed from local disk; notes carry signed links |
| notes only | `TELEGRAM_MEDIA=off`, or module `media` removed | no media is downloaded; media messages render as "(missing)" |

`scripts/stack run --rm -T telegram-backup bash bin/daily.sh --check` prints what a run would
do with the current settings. `scripts/telegram-backup.sh --no-export` (inside the scheduler)
renders and publishes what is already in the data home without contacting Telegram.

A run fails when the export fails (not signed in, session revoked, network), after rendering
what it has; the health monitor reports it.

## Privacy

- The session file `TELEGRAM_BACKUP_DIR/config/session` is a login to your account. It stays
  on the server, mode 600, and is in the nightly backup only if you set that module up.
  Revoke it any time in Telegram > Settings > Devices.
- Other people's messages to you are copied to your server, and their text is sent to the
  model provider that extracts facts for the graph (`GRAPH_LLM_*`, by default OpenAI; see
  the data-flow table in the README). Think about which chats you pick.
- The assistant sees `vault/Telegram/` read-only.
- The Telegram API terms allow exporting your own data; mass automated access can still get
  an account limited. The tool paces itself, and a first full export is the riskiest moment.

## Your Telegram application (`TG_API_ID`, `TG_API_HASH`)

Two small helpers of the backup talk to Telegram themselves: `getcontacts` (your saved
contacts, for the optional Google Contacts sync) and `getmedia` (media of a dialog whose
other side deleted their account, which the export tool cannot re-fetch). Telegram's API
terms ask every application to identify itself with its own `api_id`, so nothing is built in:
they present **your** application.

1. Sign in at <https://my.telegram.org> with the phone number of your account, open
   **API development tools**, and create an application (any title and short name; platform
   "Desktop"). Telegram shows an `api_id` (a number) and an `api_hash` (32 hex characters).
2. `./install module add telegram` asks for both; later: `./install secret TG_API_ID` and
   `./install secret TG_API_HASH`. They are stored in `secrets.env` and reach the backup's
   container only (`state/secrets/telegram.env`). `./install doctor telegram` checks they are set.

Treat the `api_hash` like a password. The pair identifies the application, not your account:
it cannot sign anyone in by itself.

The export tool, `tdl`, is a separate program with its own built-in application; the sign-in
(`./install module login telegram`) creates the session under that one, and the helpers then
use the same session. On an installation of the older layout (no `./install`), put the two
lines `TG_API_ID=...` and `TG_API_HASH=...` into `config/telegram-app.env` in the data home
(mode 600) instead; the environment wins over that file.

## Needs

`TG_API_ID` and `TG_API_HASH` (above). With the default settings, `DEEPSEEK_API_KEY` for
extraction into the graph (the embedding runs on this machine). `TELEGRAM_EXPORT_SELF_ID` if the account's id differs from the one
the bot answers.

## Checked by the install test (`E2E_FULL=1`)

A synthetic export in the format the export tool writes (one private chat, two text messages,
one photo) is placed in the data home. The pipeline, started by the scheduler in its
container without the export step: the chat becomes a note with your messages signed with
your name; the photo is served byte for byte through its signed link and answered 404 with a wrong
signature; the store holds ciphertext under encrypted names; the vault holds only notes; the
local copy is gone. The unmodified job fails for lack of a session and `./install doctor
telegram` says so.

**Not checked — needs a real account:** whether Telegram accepts the helpers presenting your
own `TG_API_ID` on a session that `tdl` signed in under its application (on the first
installation they present the application the session was created with; if yours is refused,
`getcontacts` and `getmedia` fail and the rest of the backup is unaffected), the QR sign-in, the export and media download from
Telegram, groups and channels, large chats split by year, the contact sync, feeding the graph
(`telegram-incremental` needs real model keys).

## Without a live backup

A Telegram Desktop export can be imported directly: docs/VAULT_FORMAT.md, "Trying the system
with an export".
