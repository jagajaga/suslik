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

### Signed out by Telegram

Telegram can end the server's session at any time: you (or another of your devices) removed it in
Telegram > Settings > Devices, ended all other sessions, or Telegram ended it itself. Every call then
answers `AUTH_KEY_UNREGISTERED` (or `SESSION_REVOKED`, `AUTH_KEY_DUPLICATED`, ...), and no file on the
server brings it back: only a new sign-in does. The run that sees it first

- writes `config/signed-out.json` (Telegram's code and the time, nothing else) and logs one `FATAL`
  line instead of an error per chat; the following runs ask Telegram once and take nothing else;
- the app shows Telegram account as failed ("Telegram signed Suslik out ...") with its sign-in, and
  puts one high Inbox item that opens Settings > Connections; the health check alerts
  (`telegram:signed_out`);
- a new sign-in (the app, or `./install module login telegram [label]`) removes the file, and the
  next run takes what came since.

Each account has its own session (`config/session` in its data home), and every process that opens
it holds that home's `config/.session.lock` (the run around its Telegram steps, `daily.sh --check
--online`, the app's sign-in when it replaces the file), because Telegram ends a session it sees used
from two places at once (`AUTH_KEY_DUPLICATED`).

## Several accounts

One account is the default and nothing about it changes: its data home is `TELEGRAM_BACKUP_DIR`
itself (`config/session`, `data/messages`, `config/users.json`, `logs/`), its notes are under
`vault/Telegram/`, its media under `Telegram/media/` in the store. An installation with one account
needs no setting and no migration.

More accounts of yours are listed by label in `TELEGRAM_ACCOUNTS` (config/instance.env), for
example `TELEGRAM_ACCOUNTS=work`. A label is lowercase letters, digits and `-`, at most 32 characters;
`main` is the default account, which is always backed up whether it is listed or not. Each extra
account has its own data home, `TELEGRAM_BACKUP_DIR/accounts/<label>/`, laid out like the default
one (`config/session`, `config/chats.json`, `config/users.json`, `data/`, `logs/`), and its own sign-in:

```
./install module login telegram work     # QR code: scan it in the Telegram app signed in to that account
./install doctor telegram                # checks every account's session
```

All accounts use the same application (`TG_API_ID`, `TG_API_HASH`).

| | the default account | an extra account `<label>` |
|---|---|---|
| data home | `TELEGRAM_BACKUP_DIR/` | `TELEGRAM_BACKUP_DIR/accounts/<label>/` |
| notes | `vault/Telegram/<chat>/` | `vault/Telegram/_<label>/<chat>/`, front matter `telegram_account: <label>` |
| media | `Telegram/media/<chat>/` | `Telegram/media/_<label>/<chat>/` |
| graph episodes | `Telegram · <chat> · <day>` | `Telegram (<label>) · <chat> · <day>`, watermark `feeder-state-<label>.json` |
| health | `fresh:telegram`, `telegram:incomplete` | `fresh:telegram:<label>`, `telegram:<label>:incomplete` |

- **Notes never meet.** A chat folder can never start with `_` (the backup's folder names drop a leading
  `_` or `.`), so `Telegram/_<label>/` cannot be a chat of the default account, and each account
  renders, names and cleans up only its own folders. The same chat seen from two accounts is two notes.
- **The graph keeps them apart where it matters.** The episode name and description carry the account,
  so a day fed from one account is never taken for the same day from the other. The namespaces stay the
  person's (`tg_<user id>`) and the group's (`tgchat_<id>`): Telegram's ids are the same from every
  account, so what a person said to either account lands with that one person. A group both accounts are
  in is fed once from each.
- **Jobs go through every account.** `telegram-backup` backs up the default account and then each extra one
  in turn, and `telegram-incremental` feeds them in the same order. One account failing (not signed in,
  revoked) is logged and fails the job, after the others have run.
- **People links** prefer the default account's note of a person when both accounts have one.

Only the default account has: the sign-in from the apps (Memory ▸ Telegram), the apps' backup status, the
Suslik server's Telegram index (`SUSLIK_TELEGRAM_BACKUP_HOST_DIR` mounts the default account's
`data/messages` and `config/users.json`; more would need changes in the server), the groups list for
meeting notes (`data/telegram-groups.json`), the restore tool and the Google Contacts sync (an extra account
runs it only with its own `config/google.env`). Pausing Telegram in the apps pauses every account.

The nightly backup takes an extra account's home with the rest of `TELEGRAM_BACKUP_DIR`; its media
staging (`accounts/<label>/data/media*`, emptied after each upload) and logs are not left out of it yet.

To stop backing up an extra account, take its label out of `TELEGRAM_ACCOUNTS` and revoke the session in
Telegram > Settings > Devices; its notes and data home stay until you delete them.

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

Everything of the backup that talks to Telegram presents **your** application: the sign-in,
the export tool `tdl`, and the helpers `getcontacts` (your saved contacts, for the optional
Google Contacts sync), `getmedia` (media of a dialog whose other side deleted their account)
and `getchatmembers` (the members of a small group). Telegram's API terms ask every
application to identify itself with its own `api_id`, so nothing is built in. Upstream `tdl`
signs in as Telegram Desktop (api_id 2040); Telegram ends such a session when it runs from a
server (`AUTH_KEY_UNREGISTERED` a day or two later). So the backup builds `tdl` with a `main`
that presents your application and refuses to start without it (`telegram-backup/tools/tdl`).

1. Sign in at <https://my.telegram.org> with the phone number of your account, open
   **API development tools**, and create an application (any title and short name; platform
   "Desktop"). Telegram shows an `api_id` (a number) and an `api_hash` (32 hex characters).
2. `./install module add telegram` asks for both; later: `./install secret TG_API_ID` and
   `./install secret TG_API_HASH`, or in the app: Settings ▸ Connections ▸ Telegram account
   asks for them before it signs in. They are stored in `secrets.env` and reach the backup's
   container only (`state/secrets/telegram.env`). `./install doctor telegram` checks they are set.

Treat the `api_hash` like a password. The pair identifies the application, not your account:
it cannot sign anyone in by itself.

The sign-in (the app, or `./install module login telegram`) refuses to start until both are
set, and creates the session under your application; the export and the helpers then use
the same session with the same application. A session signed in before this (under api_id
2040) has to be signed in once more. On an installation of the older layout (no `./install`), put the two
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

**Not checked — needs a real account:** the QR sign-in under your application, the export and media download from
Telegram, groups and channels, large chats split by year, the contact sync, feeding the graph
(`telegram-incremental` needs real model keys).

## Without a live backup

A Telegram Desktop export can be imported directly: docs/VAULT_FORMAT.md, "Trying the system
with an export".
