# Module `backup`: nightly encrypted backups

`scripts/backup.py` backs up the vault, the Neo4j graph (it stops Neo4j briefly for a
consistent dump), the checkout with its settings and secrets, and the modules' data into a
[restic] repository reached through any [rclone] remote. restic encrypts on the server; the
storage provider sees ciphertext only. After the backup it restores a sample and compares it.

**State: proven** by the install test with a directory as the target (below). A remote of
your own is rclone's part and is not exercised by the test.

## Setup

```
./install module login backup      # rclone's own setup: create a remote for a PRIVATE bucket or folder
# config/instance.env:  BACKUP_REMOTE=<remote>:<bucket>      (optional second copy: BACKUP_MIRROR=<remote>:<path>)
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

## How it runs

The scheduler starts it nightly at 04:30 (`bot-backup`, `OWNER_TZ`). The script itself runs in
the scheduler container; every tool is one of the stack's own run-on-demand containers,
started through the socket proxy:

| Step | Container | What it can touch |
|---|---|---|
| wait until no importer is writing to the graph (at most 45 min, then the dump is skipped and the backup marked `partial`) | — | — |
| stop Neo4j, dump it, start it | `neo4j-admin` (no network) | the graph volume; `DATA_DIR/backups/staging/neo4j`, emptied first (the dump tool overwrites without truncating) |
| the two graph servers must answer a real call again | — | restarted once if not |
| online copies of every SQLite database (people registry, promises, importer state) | — (the scheduler) | read-only on the source |
| `restic backup`, `forget`, `check` (Sundays: prune and read back 10 %) | `backup` (restic + rclone, no Docker access) | the checkout, the vault and the data directory read-only; `DATA_DIR/backups` read-write |
| optional `rclone sync` to `BACKUP_MIRROR` | `backup` | the same |
| restore test | `backup`, `neo4j-restore` (no network, a scratch directory, never the live graph) | `DATA_DIR/backups/restore-test`, removed afterwards |

Backed up: the checkout (code, `config/`, `secrets.env`, `.env`, `state/`, the registry and
the assistant's state), the vault, the data directory (importer state, the media store and its
keys, job state), the graph dump, the SQLite copies, the importers' watermarks. Left out:
caches and toolchains, importer media that is already in the media store, the backup's own
scratch areas, its password and remote credentials.

The **restore test** restores the staging area and sample files from the new snapshot, checks
every staged file against its SHA-256, runs `PRAGMA integrity_check` on every SQLite copy, and
loads the graph dump into a throwaway Neo4j, where the entity, fact, episode, node and
relationship counts must equal the counts taken from the live graph just before the dump.

If the scheduler container is restarted while Neo4j is stopped for the dump (an update in the
middle of the night), the `backup-recover` job starts Neo4j again within ten minutes and
marks the run as failed.

## Results

`./install doctor backup` reads `DATA_DIR/home/.local/state/suslik/backup-status.json`:
last backup, its age, the restore test and the restored counts. The health monitor alerts on
a failed or stale backup and on a failed restore test. Log:
`DATA_DIR/home/.local/state/suslik/scheduler/logs/bot-backup.log`.

## Restoring

```
docker exec -it <project>-scheduler-1 python3 scripts/backup.py restic snapshots
docker exec -it <project>-scheduler-1 python3 scripts/backup.py restic restore latest \
    --target <DATA_DIR>/backups/restore --include <path>
```

- **Graph:** `scripts/stack stop neo4j`, put `neo4j.dump` into `DATA_DIR/backups/staging/neo4j/`,
  `scripts/stack run --rm neo4j-admin neo4j-admin database load neo4j --from-path=/backups --overwrite-destination=true`,
  `scripts/stack start neo4j`.
- **SQLite:** the copies are in `staging/sqlite/`, named after their path with `/` → `__`;
  `manifest.json` maps each back. Stop the owning service before copying one back.
- **From another machine** (server lost): install restic and rclone, re-create the rclone
  remote, `restic -r rclone:<remote>:<bucket>/restic snapshots`, enter the password. Restore
  the checkout, the vault and the data directory to their paths, then `./install`.

## Checked by the install test (`E2E_FULL=1`)

On a clean machine with a small synthetic graph: the job succeeds in the scheduler; the dump is
taken with Neo4j stopped and Neo4j comes back with its data; the restore test loads the dump
and finds the live counts; SQLite copies pass their integrity check; the repository holds no
readable text; a second night's run replaces the dump and does not scan its own staging area;
two snapshots are listed; a Neo4j left stopped by a killed run is started by `backup-recover`.

**Not checked:** a cloud remote, the weekly prune and data read-back, a restore onto a new
machine, hours-long runs on a large graph.

## Without the scheduler

The same script runs on a machine that has restic and rclone installed and no scheduler
container (`STACK_LAYOUT=legacy`, a systemd timer or cron line); it then uses that machine's
own tools and directories.

[restic]: https://restic.net
[rclone]: https://rclone.org
