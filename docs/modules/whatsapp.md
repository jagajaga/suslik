# Module `whatsapp`: your WhatsApp history

Imports the end-to-end encrypted backup WhatsApp keeps in Google Drive: downloads it,
decrypts it with your 64-character key, merges the daily increments, puts media into the
encrypted store (module `media`, switched on with this one) and renders each chat as notes
under `vault/WhatsApp/`. Daily at 16:30 (`whatsapp-import`), after a phone's usual backup upload.

**State: experimental.** Everything after the download is proven by the install test on a
synthetic backup. The download from Google Drive needs a real backup and a Google sign-in,
and the test never ran it.

## Setup

1. In WhatsApp: Settings > Chats > Chat backup > End-to-end encrypted backup > turn on >
   **Use 64-digit encryption key instead**. Write the key down, then tap "Back up". A
   password-protected backup cannot be decrypted by this importer.
2. On the server:

```
./install module add whatsapp          # asks for the Google account of the backup and your number
./install secret WHATSAPP_DECRYPTION_KEY     # the 64 characters (0-9, a-f); typed hidden
./install module login whatsapp        # the Google sign-in (below)
./install doctor whatsapp
docker exec <project>-scheduler-1 python3 stack/scheduler/scheduler.py --once whatsapp-import
```

Settings (`config/instance.env`): `WHATSAPP_BACKUP_EMAIL`, `WHATSAPP_NUMBERS` (digits with the
country code; several numbers separated by spaces, the first is the primary). Each phone has its
own key: `./install secret WHATSAPP_DECRYPTION_KEY_<number>`; `WHATSAPP_DECRYPTION_KEY` is the
default. The apps list each further phone's key in Settings ▸ Secrets as "WhatsApp backup key
(+<last 4 digits>)"; setting it there writes the same secret. More than one phone, or a backup in
another Google account: next section.

## Several numbers and Google accounts

Each number in `WHATSAPP_NUMBERS` is imported on its own. Per number, all optional:

| Setting or secret | Default | What |
|---|---|---|
| `WHATSAPP_BACKUP_EMAIL_<number>` | `WHATSAPP_BACKUP_EMAIL` | the Google account this phone backs up to |
| `WHATSAPP_APP_<number>=business` | the ordinary app | the number is a WhatsApp Business account |
| `WHATSAPP_DECRYPTION_KEY_<number>` (a secret) | `WHATSAPP_DECRYPTION_KEY` | this phone's 64-character key |
| `WHATSAPP_STALE_HOURS_<number>` | `WHATSAPP_STALE_HOURS` | the freshness limit (0: off) |

Adding a phone whose backup is in another Google account:

```
# config/instance.env
WHATSAPP_NUMBERS=15550100199 15550100143
WHATSAPP_BACKUP_EMAIL_15550100143=other.account@example.org
WHATSAPP_APP_15550100143=business          # only for a WhatsApp Business number

./install secret WHATSAPP_DECRYPTION_KEY_15550100143
./install module login whatsapp --number 15550100143    # signs in to that number's Google account
./install doctor whatsapp
```

- **Sign-in per Google account.** The token of an account is `WHATSAPP_DATA_DIR/tokens/<email>_master.txt`,
  as before, so numbers that share an account share one sign-in, and a single-account setup keeps
  its token and paths unchanged. `./install module login whatsapp` without `--number` signs in the
  default account; the apps' sign-in does too. (A host with its own `whatsapp.env` instead:
  `whatsapp-importer/remint-token.sh <number>`.)
- **Nothing collides.** The primary's chats stay at `vault/WhatsApp/<chat>/`, its media at
  `WhatsApp/media/` in the store. Another number's chats render under `vault/WhatsApp/+<number>/`
  and its media under `WhatsApp/media/+<number>/` (two phones both have an `IMG-…-WA0000.jpg`).
  In the graph the same partner stays one namespace (`wa_<partner>`); each number's chat with them
  has its own watermark and its episodes are named `WhatsApp +<number> · <chat> · <day>`. A group
  that several of your numbers are in is fed once: from the primary's copy when it has one.
- **One number failing does not stop the others.** The job goes on with the next number and renders
  what it has; its result is written per number to `WHATSAPP_DATA_DIR/.status.<number>.json`, and
  the health monitor reports a problem per number: no key, a backup without a 64-character key
  (crypt14), a key that does not open the backup, no Google sign-in or a revoked one, a failed
  download, a backup newer than what was imported, or no import for 72 hours. A number you do not
  want imported: take it out of `WHATSAPP_NUMBERS` (or `scripts/healthcheck.py --silence <key>`).
- **A number without its own key** is tried with the default key; when that does not open its
  backup, it is reported as needing its own key, not as a failed download.
- **WhatsApp Business** is a separate Android app (`com.whatsapp.w4b`), and the downloader (`wabdd`)
  asks Google for the ordinary app's backups only. `WHATSAPP_APP_<number>=business` makes it ask as
  the Business app instead; everything after the download is the same. Not proven: no real Business
  backup has been downloaded this way. When Google refuses, that number reports a sign-in problem
  and the others go on; a Business number's "Export chat" files can always be imported by hand
  (below).

### The Google sign-in (needs you; not proven by the test)

WhatsApp's backup is not in the part of Drive an ordinary Google consent reaches; it is only
readable by a client that signs in the way an Android device does. `./install module login
whatsapp` runs the downloader's own procedure: it prints the steps (sign in at a Google page
in your browser, copy one cookie, paste it), and stores the resulting token in
`WHATSAPP_DATA_DIR/tokens/`. Google revokes that token when you change your password or sign
out everywhere; the job then fails with "master token" in its log, and you repeat the step.
This procedure depends on a third-party tool (`wabdd`) and on Google not changing that
sign-in; treat it as the fragile part.

## What runs where

| Step | Container | Has |
|---|---|---|
| download, decrypt, parse, merge increments | `whatsapp-importer` (third-party tools `wabdd`, `whatsapp-chat-exporter`, pinned) | the key (its own secrets file, no other service gets it), `WHATSAPP_DATA_DIR`, the internet. No vault, no Docker |
| copy decrypted media into the encrypted store | `media-upload` (rclone) | `WHATSAPP_DATA_DIR`, the media store and its keys |
| render notes, check freshness | the scheduler | the vault |

The decrypted database stays in `WHATSAPP_DATA_DIR` (mode 700), which no other service
mounts. Only rendered text reaches the vault; the run fails if anything but a note appears
under `vault/WhatsApp/`. Notes link to media through the signed links of the media proxy.
Without module `media` the import is text only.

Things to know: WhatsApp keeps only recent media in its backup, so most old media messages
render as "(missing)". The job fails (and the health monitor tells you) when the backup on
Drive is more than 48 hours newer than the newest imported message (`WHATSAPP_STALE_HOURS`).
The import cleans up old notes and chat folders under `vault/WhatsApp/`, but only deletes files
that start like its own notes. One other file keeps a whole old folder, so old text can stay.
Your own notes that start differently stay, and so do the export adapter's. **A note of the
import that you edited can still be deleted or replaced**: see "Read-only, and what is deleted"
in docs/VAULT_FORMAT.md. Job `whatsapp-graph` feeds the notes into the knowledge graph.

## Checked by the install test (`E2E_FULL=1`)

A synthetic backup is encrypted to crypt15 with a random 64-character key given through
`./install secret`: a full message database, a contacts database, one daily increment newer
than it, two photos. The scheduler's job, told to skip the download, then decrypts it in the
importer container, parses it, merges the increment, uploads the media through the uploader
container, and renders the vault. Checked: the key is in the importer's secrets file and no
other; the full database's message, the contact's name, the increment's text and its photo
(matched by hash) are in the note; both photos are served byte for byte through their signed
links; the store holds ciphertext; nothing but notes is in the vault; a second run changes
nothing; the unmodified job fails for lack of a Google sign-in and `./install doctor
whatsapp` says so.

**Not checked — needs a real backup and account:** the Google sign-in, the download and its
retries, a backup with `.mcrypt1`-encrypted media, several numbers in several Google accounts, a
WhatsApp Business backup, the freshness guard
against Drive's timestamp, a real database's full schema (group chats, calls, reactions).

## Without a backup key

"Export chat" files (.txt or .zip) can be imported directly: docs/VAULT_FORMAT.md.
