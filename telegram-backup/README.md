# telegram-backup

Daily incremental backup of the owner's Telegram account into the Obsidian vault:
messages become notes, media goes to the encrypted media remote, contacts go to Google
Contacts. The code lives here; everything it reads and writes lives in the **data home**
(`TELEGRAM_BACKUP_DIR`).

## Scripts (`bin/`)

Daily pipeline (the `telegram-backup` job, and `/run` in the control bot):

| File | What it does |
| --- | --- |
| `daily.sh` | Entry point. Runs the steps below in order, then uploads staged media to the media remote, refreshes `config/media-manifest.txt` and `media-stats.json`, syncs contacts, and mirrors media to the secondary remote. Holds `config/.daily.lock`. |
| `group-sizes.py` | Member count of every group into `config/group-sizes.json` (asked again after 7 days). `daily.sh` runs it first. |
| `backup.sh` | `tdl` export of the chats in [Which chats are backed up](#which-chats-are-backed-up), from each chat's watermark in `config/state.json`; downloads the new media. Logs the groups it left out and the ones `keep_groups` kept. |
| `build-all.sh` | Refreshes `chats-meta.json` and `users.json` (names of the DM partners and of the members of the groups/channels the backup takes), then renders every chat with `build-vault.py` into its own folder. |
| `vault-dirs.py` | Gives each export its own vault folder, kept in `config/vault-dirs.json` (see [Vault folders](#vault-folders)). |
| `build-vault.py` | Renders one chat's export JSON into `vault/Telegram/<dir>/` notes and sorts its media into the media stage (never into the vault). |
| `sync-google-contacts.py` | Adds new Telegram contacts to Google Contacts (add-only) through the google-actions service, which holds the Google link. Runs only when `config/google.env` exists (`GOOGLE_ACCOUNT=<label>`, no credentials). |
| `_common.sh` | Sourced by every shell script: loads the instance settings, sets `ROOT` (data home), `BIN`, `TDL`; `tb_select` is the chat rule below. |

Services:

| File | What it does |
| --- | --- |
| `telegram-bot.py` | Control bot (`telegram-bot.service`): `/chats`, `/status`, `/run`. Answers only the owner. |
| `restore-app/app.py` (next to `bin/`) | Web form (`restore-app.service`, uvicorn on 127.0.0.1:8090) where a friend logs in so their side of a dialog with the owner's old account can be restored. Starts `restore-worker.sh`. |
| `restore-worker.sh` | Exports that dialog, downloads its media with `getmedia`, renders `<slug>-Restored.md`, uploads media, pushes the note to the vault, deletes the friend's session. |

Manual tools:

| File | What it does |
| --- | --- |
| `pick-chats.sh` | Editor checklist of groups/channels to back up (the bot's `/chats` does the same). |
| `fetch-large.sh` | Fetches media above a size cap that an earlier capped run skipped. |
| `import-p1.sh`, `import-p2.sh` | Import a friend's Telegram Desktop export from a Drive link: phase 1 downloads, converts and renders; phase 2 uploads media and pushes the notes. |
| `tg-desktop-import.py`, `tg-html-import.py`, `tg-textlog-import.py`, `tg-dumper-import.py` | Converters from other export formats into the JSON `build-vault.py` reads. |
| `google-auth.py`, `google-auth-headless.py` | One-time Google OAuth of the older, self-held link; the contact sync no longer reads it (it goes through google-actions). |

## Data home (`TELEGRAM_BACKUP_DIR`)

```
config/   session/ (tdl login), state.json, chats.json, chats-meta.json, users.json,
          group-sizes.json, vault-dirs.json,
          media-manifest.txt, media-stats.json, contacts-stats.json,
          s3.env, bot.env, restore.env, google.env   (secrets: mode 600, never in git)
data/     messages/<id>__<slug>/<date>.json, media/, media-stage/, restore/, restore-sessions/
logs/     daily-<date>.log, backup-<date>.log, restore-*.log, bot.log
vault/    Telegram/<dir>/<dir>.md     (staging copy; rsynced to VAULT_HOST_DIR/Telegram)
restore-app/verify.jpg   the photo the restore form shows
```

## Which chats are backed up

`tb_select` in `bin/_common.sh` decides, for `backup.sh` and for the name directory `build-all.sh` builds:

- every private chat;
- every group with at most `TELEGRAM_MAX_GROUP_MEMBERS` members (default 25; owner: "no groups
  backup where there are more than 25 people"), counted by `group-sizes.py`. A group whose count is unknown
  is left out;
- except the groups in `keep_groups` of `config/chats.json`, backed up whatever their size or unknown count.
  This is the owner's explicit keep list; edit it by hand. Entries are ids or `{"id": …, "name": …, "why": …}`;
  `pick-chats.sh` and the bot's `/chats` leave it alone;
- channels only when picked (`picked` in `config/chats.json`: `pick-chats.sh` or the bot's `/chats`).

Each run logs one line: the groups left out with their counts, then the ones `keep_groups` kept anyway.

## Vault folders

A chat's notes go to `vault/Telegram/<dir>/<dir>.md` and its media to `<MEDIA_REMOTE>Telegram/media/<dir>/`.
`<dir>` is the chat's slug, unless another chat with the same visible name already has that folder: then it
is `<slug>_<id>`. `config/vault-dirs.json` (`{"<id>__<slug>": "<dir>"}`) records each export's folder the first
time it is rendered and is never rewritten, so a chat keeps its folder, its links and its media paths. When
same-named chats are first seen together, the slug goes to the chat whose note is already there. Losing
the file is safe: it is rebuilt by the same rule.

## Settings (`config/instance.env`)

| Key | Used for |
| --- | --- |
| `TELEGRAM_BACKUP_DIR` | The data home. Required by everything. |
| `VAULT_HOST_DIR` | The Obsidian vault the notes are pushed to. |
| `OWNER_NAME` | The name the owner's own messages are rendered under. |
| `TELEGRAM_EXPORT_SELF_ID` | The owner's user id inside exports (the old account). |
| `TELEGRAM_OWNER_ID` | Who the control bot answers and notifies (`TG_BOT_OWNER` in `bot.env` wins). |
| `RCLONE_BIN` | rclone binary. |
| `MEDIA_REMOTE` | rclone remote for media; files go to `<MEDIA_REMOTE>Telegram/media`. |
| `TELEGRAM_MEDIA_MIRROR_REMOTE` | Secondary media mirror (rclone path). Empty: no mirror. |
| `TELEGRAM_MIRROR_MAX_DURATION` | Longest the mirror may run in one daily run (rclone duration, default `3h`); the next run continues. |
| `TELEGRAM_MAX_GROUP_MEMBERS` | Largest group backed up (default 25); see `keep_groups` above for exceptions. |
| `TELEGRAM_DOWNLOAD_TIMEOUT` | Seconds one chat's media download may take (default 3600). A stalled download is stopped, the chat's watermark stays, and the next run resumes it. |
| `MEDIA_S3_ENV` | Media settings file (`S3_REMOTE`, `S3_PUBLIC_BASE`, `MEDIA_PROXY_BASE`, `MEDIA_HMAC_SECRET_FILE`). Default `<data home>/config/s3.env`. |
| `GOOGLE_PRIMARY_ACCOUNT` | Account label for the contacts sync when `google.env` has no `GOOGLE_ACCOUNT`. |
| `SEVENZIP_BIN` | 7-Zip binary for `import-p1.sh`. Default `7zz` on `PATH`. |

A missing required key stops the script with a message naming the key.

## Building the tools

`bin/tdl`, `bin/getmedia` and `bin/getcontacts` are not in git:

```
telegram-backup/tools/build.sh            # into telegram-backup/bin
telegram-backup/tools/build.sh /some/dir  # elsewhere
```

The two Go helpers are this project's own code over `gotd/td` (MIT) and `bbolt` (MIT): they
read and update the session file `tdl` keeps (`session.go` documents its format) and contain
no `tdl` code; `tdl` itself runs only as a separate program. They present the Telegram
application named by `TG_API_ID` and `TG_API_HASH` (docs/modules/telegram.md).

`tools/tdl` is `tdl` itself (AGPL-3.0, the version its `go.mod` pins, checked by `go.sum`) with a
`main.go` that changes one thing: every command presents the same application, `TG_API_ID` and
`TG_API_HASH`, and refuses to start without them. Upstream signs in as Telegram Desktop's api_id
2040, and Telegram ends such sessions when they run from a server.

It builds `tools/getmedia`, `tools/getcontacts`, `tools/getchatmembers` and `tools/tdl` with the
pinned Go (local `go`, else the golang image). The Go pin is at the top of `build.sh`. Building twice gives the same bytes (`make go-proof` checks it,
with `tools/release-build.sh`, nightly and for every release).

A release ships the four Go programs prebuilt for linux/amd64 and linux/arm64 (`<tool>-linux-<arch>`,
`tools/release-build.sh`, listed in `SHA256SUMS`): compiling them holds about 3 GB of memory, more than
a 4 GB server has to spare. `setup.sh` fetches the ones for its server into `prebuilt/` and checks them;
`scripts/stack` then builds the image with `TOOLS_STAGE=tools-prebuilt`, which installs them
(`PREBUILT=prebuilt tools/build.sh`, checked again) and needs no Go toolchain. Without them the image
compiles them, and its build log says so.

Container image (not in compose): `docker build -t mybot/telegram-backup:dev telegram-backup/`.
Mount the repo's `config/` at `/opt/mybot/config` and the data home at its
`TELEGRAM_BACKUP_DIR` path; set `RCLONE_BIN=/usr/local/bin/rclone` and mount an rclone config.
