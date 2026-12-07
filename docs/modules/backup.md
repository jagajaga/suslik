# Module `backup`: nightly encrypted backups

`scripts/backup.py` backs up the vault, the Memgraph graph (an online snapshot: nothing is
stopped), the checkout with its settings and secrets, and the modules' data into a
[restic] repository reached through any [rclone] remote. restic encrypts on the server; the
storage provider sees ciphertext only. After the backup it restores a sample and compares it.

**State: proven** by the install test with a directory as the target (below). A remote of
your own is rclone's part and is not exercised by the test.

## Setup

**From the setup page.** Backups are set up with the server, with nothing to copy on the cloud paths:

- **Hetzner** (the default there): the page makes a 1 TB Storage Box (`bx11`) in the same account with the cloud
  token (`api.hetzner.com`), in Falkenstein or Helsinki, whichever is nearer the server. The new server makes its own
  ed25519 key at its first step and shows only the public half in its setup status; the page puts that key in the box
  (with a long random password the page makes and sends only to Hetzner, never to the server). Once the box is active
  the page gives the server its address and user; the server reaches it over sftp (port 23) with its own key.
- **DigitalOcean** (the default there): the page makes a Spaces access key with the cloud token, gives its two halves
  to the server only, and the server makes a private bucket with it in the droplet's region (or the nearest one).
- **Any S3-compatible bucket** (any path; Hetzner Object Storage, DigitalOcean Spaces, Amazon S3, Backblaze B2,
  Cloudflare R2 and others): an address, a bucket or none, an access key and a secret key, which go only to the new
  server (the gate's feature keys `BACKUP_S3_*`), never to the cloud provider.
- **No backups**, with a warning; never chosen for the person.

The server (`scripts/backup_dest.py`) then:

1. checks the place from itself before the install: for a bucket, makes it when none is named
   (`suslik-backup-<10 random>`, private) and refuses one that already holds another backup (`restic/config`); for
   either, writes, reads back and deletes a test object and sees it gone (a new Storage Box is retried for up to
   15 minutes while its name starts to resolve);
2. writes the rclone remote (`suslik-s3`, or `suslik-box` over sftp with the key inline) in
   `DATA_DIR/backups/config/rclone.conf` (mode 600) and `destination.json` beside it (what the apps show), sets
   `BACKUP_REMOTE` (`suslik-s3:<bucket>` or `suslik-box:suslik`) and switches the module on;
3. puts the encrypted media store (photos and files from Telegram, WhatsApp and Gmail) in the same place under
   `media/`: its remote in `DATA_DIR/media/config/rclone.conf` and `MEDIA_STORE_REMOTE`, which
   `scripts/stack-init.py` uses when it makes the store's `[mediacrypt]` remote (when an import is first turned on);
4. after the assistant is up, creates the repository and runs the first backup with its restore test (the nightly job
   once), and the done screen says "Backups: on, to <place>" and how the first backup went, or why it is off.

A bucket that fails the check, or none, never stops setup: backups stay off and the page says so. **Without a bucket**
the media store, once an import is on, is kept on the server's own disk (encrypted), which a long chat history can fill;
the page's "No backups" choice and the done screen say so.

**Change where backups go** in the apps (Settings ▸ Backups): the same fields and the same check, as the signed change
`backup.destination` (suslik/docs/API.md). The repository in the new place is made with the same backup key, and a full
first run starts there; backups already made stay where they were. The media store moves with it only while it holds
nothing yet: files already stored stay where they are, because the links in notes point there (the answer says so).

**By hand:**

```
./install module login backup      # rclone's own setup: create a remote for a PRIVATE bucket or folder
# config/instance.env:  BACKUP_REMOTE=<remote>:<bucket>      (copies to other places: "Copies of your backup" below)
./install module add backup        # builds the tools image, creates the repository and its password
./install doctor backup
```

Asked interactively, `./install module add backup` offers a directory under the data
directory (`DATA_DIR/backups/repo`) as the target. That is a real restic repository and good
for trying the module, but it is on the same disk: it protects against a mistake, not against
losing the machine. `./install doctor backup` keeps saying so. A directory target must be
under `DATA_DIR/backups/` (mount another disk there), because that is the only place the
backup container may write.

**Copy the repository password into a password manager now:**
`DATA_DIR/backups/config/restic-password`. Without it the backup is unreadable, and the
server that holds the only copy is the thing you are insuring against. The password and the
remote's credentials (`DATA_DIR/backups/config/rclone.conf`) are deliberately not inside the
backup.

**Copy the vault key off the server too.** `state/secrets/connector-vault.key` opens the logins the
connectors saved; a backup restored without it brings those logins back unopenable. Save a copy
(a new file, mode 600) and move it next to the password:

```
python3 scripts/server_proof.py export-vault-key DATA_DIR/home/.local/state/suslik state/secrets/connector-vault.key ~/vault.key
```

## What the server saves as proof (scripts/server_proof.py)

- `server-identity.json` (made by `scripts/stack-init.py`): the server's id, whether it was a new install
  (`origin: install`) or an update of one that ran before (`existing`), and the id (not the value) of its vault
  key. When that key is gone or replaced, stack-init says so on every run and the apps show it (`vaultKey.state:
  lost`) until the old key is put back or `server_proof.py forget-lost-key STATE_DIR` is run.
- `backup-verified.json` (made by the restore test): the newest snapshot that restored with no problem, and
  whether it holds the vault key in use now. A failed run never writes it. The apps read it as
  `BackupSummary.verified` and say first what `problem` is: not set up, failed, restore failed, never verified,
  or more than three days old.

## How it runs

The scheduler starts it nightly at 04:30 (`bot-backup`, `OWNER_TZ`). The script itself runs in
the scheduler container; every tool is one of the stack's own run-on-demand containers,
started through the socket proxy:

| Step | Container | What it can touch |
|---|---|---|
| wait until no importer is writing to the graph (at most 45 min, then the snapshot is skipped and the backup marked `partial`) | — | — |
| `CREATE SNAPSHOT` in the running Memgraph, then the new snapshot file hard-linked into `DATA_DIR/backups/staging/memgraph` | `memgraph` (through `docker exec`) | the graph's own snapshot directory |
| online copies of every SQLite database (people registry, promises, importer state) | — (the scheduler) | read-only on the source |
| `restic backup`, `forget`, `check` (Sundays: prune and read back 10 %) | `backup` (restic + rclone, no Docker access) | the checkout, the vault and the data directory read-only; `DATA_DIR/backups` read-write |
| optional `rclone sync` to `BACKUP_MIRROR`, after the mirror check below | `backup` | the same |
| restore test | `backup`, `memgraph-restore` (no network, a scratch directory, never the live graph) | `DATA_DIR/backups/restore-test`, removed afterwards |

**The second copy (`BACKUP_MIRROR`).** `rclone sync` deletes whatever the source doesn't have, so before it runs
`check_mirror()` makes sure the place is this backup and nothing else:

| What is there | What happens |
|---|---|
| nothing, or the folder doesn't exist (also `lost+found` on a fresh disk) | a new copy is made |
| this backup: restic opens it with this backup's password and its repository id is this backup's (the id survives format upgrades; after one, the new `config` is copied first) | synced as before |
| this backup's unfinished first copy: only restic's own files, and no keys or only this backup's keys | completed |
| another restic repository (another password, or another id), other files, or keys of another backup | **not touched**: no copy, no deletion, alert `backup:mirror` with the reason and the way out (empty that folder, or point `BACKUP_MIRROR` elsewhere) |
| it can't be checked (listing or restic failed, a timeout) | not touched this night; alert; checked again next night |

Hardened layout: the backup container can write only under `DATA_DIR/backups`, so a local-folder mirror elsewhere is
refused with an alert (before, its "copy" went into the container's throwaway layer and looked successful). Use an
rclone remote. Tested with real restic and rclone on a local folder and an rclone `local` remote; Dropbox and other
remotes use the same calls but weren't tested here. The main backup's result never depends on the mirror; its state
(`ok`, `new`, `refused`, `unchecked`) is kept as `mirror_state`.

Backed up: the checkout (code, `config/`, `secrets.env`, `.env`, `state/`, the registry and
the assistant's state), the vault, the data directory (importer state, the media store and its
keys, job state), the graph snapshot, the SQLite copies, the importers' watermarks. Left out:
caches and toolchains, importer media that is already in the media store, the backup's own
scratch areas, its password and remote credentials, and Memgraph's live files (they change
while restic reads them; the snapshot in the staging area is the consistent copy).

What is backed up comes from each part's description (`connectors/platform/*/connector.json`,
its `stores` and `backup` block); `python3 scripts/backup.py plan` prints the resulting lists.
A host may add its own paths, things that are not Suslik's, in the instance file
`config/rules/backup-extra.json` (format: `config/rules/backup-extra.example.json`; paths may
start with `~/`). No file means no additions. When the plan cannot be trusted (that file cannot
be read, a description the backup needs is refused, or on a host without `./install` a setting
a part needs, such as `MEETING_SYNC_DATA`, is not set) every part that resolves is still backed up and
restore-tested, but the run is recorded as failed and the monitor alerts at once (`backup:plan`).

The **restore test** restores the staging area and sample files from the new snapshot, checks
every staged file against its SHA-256, runs `PRAGMA integrity_check` on every SQLite copy, and
boots the graph snapshot in a throwaway Memgraph, where the entity, fact, episode, node and
relationship counts must equal the counts taken from the live graph just before the snapshot.

If the scheduler container is restarted in the middle of a run (an update in the middle of the
night), the `backup-recover` job marks the run as failed within ten minutes.

## Copies of your backup (your own add-ons)

A **copy** sends the backup, after each night's run, to another place of yours, so losing one provider loses nothing.
It is not a setting: it is one of your add-ons ([connectors.md](connectors.md) "Add-ons"), the `backup-copy` recipe.
You ask for it ("mirror my data to my Dropbox"; the assistant proposes `my-copy-dropbox` with
`"addon": {"recipe": "backup-copy", "with": {"kind": "dropbox", "folder": "…"}}`) or add it in the app, and approve it
on the add-on sheet. It then waits for its setup: you sign in to the place in the app and turn the copy on there, with
your device's confirmation. Places: Dropbox and Google Drive (Google: only the files Suslik makes). Up to four copies.
Pausing is confirmed on your device (`backup.copy.pause`; unlike other add-ons, because it lowers protection);
removing is the add-on's own (Settings ▸ Connections ▸ Your add-ons) and never deletes what is already in the place. The Backups page lists the same copies with their setup and Copy now.

- **Signing in** uses rclone's own sign-in (Suslik keeps no client of its own): the app opens the provider's page,
  you allow **rclone** (the copying tool Suslik uses), and the provider sends the browser back to
  `http://localhost:53682/`, which the app catches on the device itself (loopback only) and passes to the server.
  Elsewhere you paste that address. The server runs `rclone authorize` in a short-lived `backup` container
  (`stack/backup/copy-signin.sh`), hands it the answer, and keeps the token in the copy's own file. The token, the code
  and rclone's output are never logged or answered back.
- **Before it can be turned on** the server checks the place: the account you signed in to (shown in full, to you
  only) and the mirror guard above on its folder (empty: the first copy uploads everything; this backup: only what
  changed; anything else: refused). Turning it on is the signed `backup.copy.on`, naming exactly that copy, folder,
  account and sign-in; a new sign-in needs a new confirmation, and a copy that is or was on can't be signed in again.
  Resume (only from paused) and Copy now are not signed.
- **Every night**, after the backup and `BACKUP_MIRROR`, each copy that is on gets the repository with the same
  `rclone sync` and the same guard. A copy made here keeps it in `<folder>/<the repository's id>`, so after "Change
  where backups go" a new copy starts beside the old one. A copy never fails the backup or another copy; its own
  result is in `backup-status.json` (`copies.<id>`), on the page and in the health report (`backup:copy:<id>`).
- **Copy now** runs one copy (`backup.py copy <id>`, one start an hour). Copies hold their own lock
  (`copies.lock`), never the backup's: a long first copy never costs a night's backup. A night that finds a Copy now
  running leaves its copies to it.
- **Where it is kept:** `DATA_DIR/backups/config/copies.json` (the list; no secret) and
  `DATA_DIR/backups/config/copies/<id>.conf` (the sign-in, one rclone section, mode 600), beside the backup's password
  and left out of the backup like it. A run reads a config made of `rclone.conf` plus the copy's section; a token
  rclone renews during the run goes back into a file only while that file is unchanged since the run began.

**Turning `BACKUP_MIRROR` into a copy.** An installation set up with `BACKUP_MIRROR` keeps working as it is. To make
it a copy you can see and change in the apps, run on the server, as the installation's user:

```
python3 scripts/backup_copies.py adopt --dry-run     # what it would do, without values
python3 scripts/backup_copies.py adopt
```

It makes the copy `on` with the same remote (its section copied, renamed) and the same folder, lists it among your
add-ons (`connectors/my-copy-dropbox/definition.json`, as if you had asked for it), carries the mirror's last result
over, copies `config/instance.env` aside (`instance.env.pre-adopt-<time>`) and then clears
`BACKUP_MIRROR`. The next night's guard finds the same backup there and copies only what changed. `rclone.conf` is
not changed. To undo it: `python3 scripts/backup_copies.py unadopt <id>` (puts `BACKUP_MIRROR` back).

## Results

`./install doctor backup` reads `DATA_DIR/home/.local/state/suslik/backup-status.json`:
last backup, its age, the restore test and the restored counts. The health monitor alerts on
a failed or stale backup and on a failed restore test. Log:
`DATA_DIR/home/.local/state/suslik/scheduler/logs/bot-backup.log`.

## The Backups page in the apps

Settings ▸ Backups in the Android, Mac and iPhone apps reads the summary of `GET /api/v1/connect` (`BackupSummary`,
suslik/docs/API.md): the last backup and restore test, whether a run is under way, the second copy's state in plain
words (never rclone's text or the place), and whether the backup key is confirmed. Two actions, on this layout only:

- **Back up now** runs `scripts/backup.py run --manual` in the scheduler's container (scripts/connector.py starts it;
  scripts/backup_page.py checks it): snapshot, upload and the second copy only, no retention, prune or check and no
  restore test, which stay the nightly run's. It is not a scheduler job, so the night's run is never moved; a nightly
  run that finds a manual one running waits for it (up to 6 hours). One start an hour (`backup-manual.json` in the state
  folder). A daytime run waits at most 10 minutes for the graph, then backs up without a fresh graph snapshot:
  `last_backup_result: partial`, which the page shows as its own state. Log: `scheduler/logs/bot-backup-manual.log`.
- **The backup key** (scripts/backup_key.py) is shown once per signed request from the owner's device: the request's
  record is written to `backups/config/backup-key-exports/` and synced before the password file is read, so the same
  signature never shows it twice. The owner then types three of its 8-character groups back; the confirm record
  (`backups/config/backup-key-confirmed.json`) names the password file by inode and modification time only, nothing of
  the key, so a new password file is not confirmed. Both live beside the password, which the backup leaves out. The
  key is never logged, never in a notification, and never kept by the gateway.

## Restoring

```
docker exec -it <project>-scheduler-1 python3 scripts/backup.py restic snapshots
docker exec -it <project>-scheduler-1 python3 scripts/backup.py restic restore latest \
    --target <DATA_DIR>/backups/restore --include <path>
```

- **Graph:** `scripts/stack stop memgraph`; move `DATA_DIR/memgraph/data/snapshots` and
  `DATA_DIR/memgraph/data/wal` aside; put the restored `staging/memgraph/memgraph.snapshot` into
  a new, empty `DATA_DIR/memgraph/data/snapshots/` (owned by the installation's user);
  `scripts/stack start memgraph`. It recovers from the snapshot at start (minutes for a large
  graph: the vector and text indexes are rebuilt).
- **SQLite:** the copies are in `staging/sqlite/`, named after their path with `/` → `__`;
  `manifest.json` maps each back. Stop the owning service before copying one back.
- **From another machine** (server lost): install restic and rclone, re-create the rclone
  remote, `restic -r rclone:<remote>:<bucket>/restic snapshots`, enter the password. Restore
  the checkout, the vault and the data directory (and the assistant's home, when `OPENCLAW_CONFIG_DIR`
  keeps it outside the checkout) to their paths, then `./install`.

## Checked by the install test (`E2E_FULL=1`)

On a clean machine with a small synthetic graph: the job succeeds in the scheduler; the graph
snapshot is taken online and the live graph is never restarted; the restore test boots the
snapshot and finds the live counts; SQLite copies pass their integrity check; the repository
holds no readable text; a second night's run replaces the snapshot and does not scan its own
staging area; two snapshots are listed; a run killed mid-way is recorded as failed by
`backup-recover`, and the next run succeeds.

**Not checked:** a cloud remote, the weekly prune and data read-back, a restore onto a new
machine, hours-long runs on a large graph.

## Without the scheduler

The same script runs on a machine that has restic and rclone installed and no scheduler
container (`STACK_LAYOUT=legacy`, a systemd timer or cron line); it then uses that machine's
own tools and directories.

[restic]: https://restic.net
[rclone]: https://rclone.org
