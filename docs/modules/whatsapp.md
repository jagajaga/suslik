# Module `whatsapp`: your WhatsApp history

Imports the end-to-end encrypted backup WhatsApp keeps in Google Drive: downloads it,
decrypts it with your 64-digit key, merges the daily increments, puts media into the
encrypted store (module `media`, switched on with this one) and renders each chat as notes
under `vault/WhatsApp/`. Daily at 13:00 (`whatsapp-import`).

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
./install secret WHATSAPP_DECRYPTION_KEY     # the 64 digits; typed hidden
./install module login whatsapp        # the Google sign-in (below)
./install doctor whatsapp
docker exec <project>-scheduler-1 python3 stack/scheduler/scheduler.py --once whatsapp-import
```

Settings (`config/instance.env`): `WHATSAPP_BACKUP_EMAIL`, `WHATSAPP_NUMBERS` (digits with the
country code; several numbers separated by spaces, the first is the primary and the others
render under `WhatsApp/+<number>/`). Each phone has its own key:
`./install secret WHATSAPP_DECRYPTION_KEY_<number>`; `WHATSAPP_DECRYPTION_KEY` is the default.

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
in docs/VAULT_FORMAT.md. WhatsApp notes are searched by the assistant but are not
fed into the knowledge graph yet.

## Checked by the install test (`E2E_FULL=1`)

A synthetic backup is encrypted to crypt15 with a random 64-digit key given through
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
retries, a backup with `.mcrypt1`-encrypted media, several numbers, the freshness guard
against Drive's timestamp, a real database's full schema (group chats, calls, reactions).

## Without a backup key

"Export chat" files (.txt or .zip) can be imported directly: docs/VAULT_FORMAT.md.
