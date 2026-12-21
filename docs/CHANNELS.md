# Release channels

Suslik (the server and its apps) is released on three channels. A server and the apps paired with it are always
on the same one.

| Channel | Source | Who runs it | Published as |
|---|---|---|---|
| **stable** | a tag `vX.Y.Z` | everyone by default; new installs | a full GitHub release, "latest" |
| **upstream** | the branch `main` | people who want each change as soon as it is merged | a pre-release `vX.Y.Z` per green push |
| **experimental** | the branch `experimental` | one owner, as a second, disposable instance beside their own | a pre-release `exp-N` per green push |

Stable and upstream are described in [UPDATES.md](UPDATES.md#channels-stable-and-upstream): the same builds, and
promoting an upstream build makes it stable without building it again. Experimental is different in kind. It is
not a third setting of a normal server, but a **separate instance and separate apps**, so that an experiment
cannot break the server or the apps someone relies on every day.

## Branches and tags

- `main`: what upstream runs. Every change reaches it by a pull request that passed CI (`CI verdict`).
- `experimental`: `main` plus the features under trial. It has the same protection as `main` (the `CI verdict`
  check, no force pushes, no deletion). Features under trial reach it by pull requests based on `experimental`.
  A feature graduates by a pull request of its own onto `main`, never by merging `experimental` into `main`.
- Tags: `vX.Y.Z` is stable or upstream (the GitHub release kind says which). `exp-N` is experimental. Every
  updater that exists today (`scripts/auto_update.py`, `scripts/update-check.py`, the apps' updates in
  `suslik/src/app-releases.js`) takes only `vX.Y.Z` tags, or only assets with the stable and upstream names,
  so an experimental build can never reach a stable or upstream server or app, old ones included.

### How experimental follows main

Experimental is kept close to `main`, so that a feature which graduates needs little rework and the trial runs
on today's code:

1. About once a day (and by hand), CI merges `main` into `experimental` in a scratch branch, with a merge commit:
   never a rebase, never a force push, so the history the features are built on stays put. The daily schedule
   cannot be relied on (GitHub fires it hours late, or not at all), so a green push to `main` starts the merge
   too, once the oldest commit of `main` that `experimental` lacks is 20 hours old.
2. If the merge conflicts, nothing moves: an issue names the conflicting files, and someone resolves them in a
   pull request onto `experimental`.
3. If it merges cleanly, the full test run checks the merged commit, exactly as it checks a pull request.
   Only when it passes does `experimental` move to that commit (a fast forward). If `experimental` moved in the
   meantime, the next day's run starts over.

## CI per channel

| Event | What runs | What is published |
|---|---|---|
| pull request (onto `main` or `experimental`) | `test.yml`: lint, guards, tests, the changed images built and scanned | nothing |
| nightly run of `main` | `test.yml` in full | upstream: the release-draft build as a pre-release `vX.Y.Z` (never latest) |
| `promote.yml` by hand | nothing is built | stable: an upstream build becomes the full release, latest |
| nightly run of `experimental` | `test.yml` in full, then `experimental.yml` | experimental: every image of the stack for linux/amd64, scanned and pushed by digest, and a pre-release `exp-N` with `images.lock`, `images.inputs` and `SHA256SUMS` (no setup page, no tarball: nobody installs an experimental build from scratch) |
| daily, or a green push to `main` once `experimental` lags it by 20 hours | `experimental.yml` | `main` merged into `experimental`, as above |

The experimental images are built for amd64 only and from the build cache, unlike a release's (both
architectures, from scratch): they run on one known machine and are replaced by the next push. Like an upstream
build, an experimental build builds only the images whose inputs changed since the previous `exp-N` and keeps the
others' digests (`images.inputs`, docs/DEVELOPMENT.md).

The apps follow the same pattern: each app repository has its own `experimental` branch, kept up to date with
its main branch the same way, and CI publishes every green push to it as a pre-release `exp-…`.

## The apps on each channel

A stable or upstream server serves its apps the builds of its channel (`suslik/src/app-releases.js`). An
experimental server reads only the `exp-…` releases, and only the experimental asset names:

| App | Normal (stable, upstream) | Experimental |
|---|---|---|
| Android | its application id; release assets `update.json`, `suslik.apk` | a separate app: the application id plus `.exp`, named "Suslik Exp"; assets `update-exp.json`, `suslik-exp.apk` |
| Mac | its bundle id; `sparkle.json` and the zip it names | a separate app: the bundle id plus `.exp`, named "Suslik Exp"; `sparkle-exp.json` and its zip |
| iPhone | its bundle id | the bundle id plus `.exp`, named "Suslik Exp" (distribution comes later) |

The experimental apps carry an "EXP" badge on their icon. Because their ids differ, they install next to the
normal apps, keep their own data and keychain items, and are paired with the experimental server only. Their
update feed is that server's: the Mac app's Sparkle feed is the appcast of the server it is signed in to, and
the Android app's updates come from the server too. So the experimental server builds both from the `exp-…`
releases (`SUSLIK_APP_CHANNEL=experimental`), and no other server ever lists them. The builds are signed with the
same keys as the normal apps.

## The experimental instance beside a normal one

The experimental instance runs on the same machine as the owner's own server, which it must never change. It is
the same stack (`stack/compose.yml`) as a second compose project, with a settings fragment for a side instance
(`stack/optional/suslik/`), and only what the trial needs:

- **Its own everything that is written.** Its own checkout, `DATA_DIR`, `STATE_DIR`, assistant home and setup
  state directory; its own compose project name, `STACK_NET` and networks (none shared with the main instance);
  its own secrets, graph password, app pairing and gateway. Nothing of it is in the main instance's backups:
  it is disposable.
- **Only three services:** memgraph, graph-tools and suslik-gateway. Every other always-on service of the stack
  (the assistant, the scheduler and its jobs, the Docker proxy, the feeders' MCP server, the connector, the
  proxies, the embedder) is switched off by the fragment, so there is no second assistant, no second bot token,
  no job, no backup and no feeder. A trial that needs another service switches it on in its own pull request
  and says what it costs.
- **The main instance's data, read-only.** The vault (and with it the calendar), the people registry, the roster
  and the connectors' registry are mounted read-only from the main instance. The graph too (below).
- **Its own entrance.** The gateway listens on the loopback address only, on a port of its own. The machine's
  front door gives it a name of its own over HTTPS. That name is set on the machine, never in this repository.
- **Limits.** Memory caps with no swap (`mem_limit` equal to `memswap_limit`), CPU caps, and an OOM score that
  makes the kernel pick an experimental container first if the machine ever runs out of memory.

### The graph: the main instance's snapshot, read-only

Memgraph Community has no read-only users, so the experimental instance gets a Memgraph of its own. That Memgraph
loads the main instance's newest snapshot, read from the main instance's snapshot directory, which is mounted
**read-only** into it. It runs with the write-ahead log, periodic snapshots and the snapshot on exit all off, so
it never writes a durability file. What it changes lives in its memory until the next refresh, and its text
indexes are rebuilt in its own directory. The kernel's read-only mount is what guarantees that it cannot write to
the main graph. Mounting instead of copying matters because a large graph's snapshot can be many gigabytes, and
a copy would need that much free disk every night.

Memgraph reads the snapshot only while it recovers at start, and closes it. A file the main instance deletes
while it is being read stays readable to the reader that has it open, but a refresh still keeps away from the
main instance's snapshot times.

**The nightly refresh** restarts the experimental Memgraph, so it loads the newest snapshot. It runs at night,
away from the main instance's backup and snapshot times, and skips (keeping yesterday's graph, or none) when:

- a live call is in progress on the main instance; it tries again later, until a deadline;
- the newest snapshot changed in the last minutes (the main instance may still be writing it);
- free disk, where the experimental instance writes or where Docker keeps its data, would fall below a floor
  (the rebuilt text indexes need room);
- the memory the machine has available would leave the main instance too little after the experimental Memgraph
  fills its cap.

After the start it checks that the graph recovered (it has nodes) and that the container holds no file of the
snapshot directory open, and logs one line either way.

### Circles: the labelling run

Contours (circles phase 1) keep nothing in this Memgraph: the owner's definitions, his own labels and statements
live in this instance's `DATA_DIR/circles`, and the labels made by contour-label (`graph-tools/contour_label.py`) in
`DATA_DIR/circles/labels`, keyed by each fact's and conversation's own id and the hash of its text. It labels the
raw-text units of the vault too (`VAULT_HOST_DIR`, mounted read-only), cut as the raw-text index cuts them (a log's
day, or a piece of a note), keyed `path#unit`. A snapshot reload keeps those ids and texts, so the labels survive the
nightly refresh. There is no scheduler here, so
`scripts/experimental.py label` runs one pass of contour-label: only where circles is on (`SUSLIK_CIRCLES_DIR`),
never during a live call on the main instance, only with a loaded graph, and only while the disk floors and the
memory left to the main instance hold. Each pass is capped (`CONTOUR_LABEL_RUN_USD`, `CONTOUR_LABEL_DAY_USD`) and is
quiet when nothing changed. Run it from cron right after `refresh-graph`, and every 10 minutes during the day, so
that "Suggest my contours" in the apps gets its answer within minutes.

Each pass also suggests each of the owner's parts its kind (job, hobby, family), from which Circles proposes one circle
per job, hobby and family group (graph-tools/contour_label.py, "Kinds"). `scripts/experimental.py kinds` does only that,
by hand: one short model call with nothing but the parts' names and descriptions, never his memory, and nothing at all
while `circles/labels/kinds.json` is newer than his definitions. Its model is `GRAPH_LLM_PROVIDER`, else, with
`AI_PROVIDER=claude-subscription`, the main instance's assistant's subscription (read-only, as trip-detect's), under the
cap in `data/graph-subcap`. It is in no line `cron-block` prints, which never starts contour-label: it runs when
someone runs it.

### Circles: the front desk

Circles phases 2 and 3 (people ask the owner's Suslik by link, and every answer is one the owner signs) add five
services and an edge. None runs on an experimental instance until its own settings switch them on deliberately, with
`COMPOSE_PROFILES=experimental-circles`. `scripts/stack` takes only `experimental-*` profiles from that setting, and
only on an experimental instance. The services are desk-gate, desk-core, desk-llm, desk-llm-proxy, desk-egress and
the day signer, plus desk-edge. The run-on-demand jobs (desk-export, draft-check, desk-inputs) are started by cron, never by `up` (below).

What it costs when on:

- **Memory:** caps of about 2 GB in all, with no swap: desk-gate 256 MB, desk-core 512 MB, desk-llm 192 MB,
  desk-llm-proxy 256 MB, desk-egress 128 MB, the day signer 512 MB, desk-edge 64 MB. The kernel takes them first if
  the machine runs out.
- **CPU:** caps of 3.75 cores in all.
- **Disk:** a few MB in this instance's own `DATA_DIR/circles`. Nothing lives in its Memgraph.
- **Money:** one model call per question that allows it: on the Claude subscription of the main instance's
  assistant (its token, read-only) when this instance's settings say it runs on one (`AI_PROVIDER=claude-subscription`),
  or on `DESK_LLM_API_KEY` when that is set.

**The scheduled jobs.** There is no scheduler here, so this machine's cron starts them, with the four lines that
`scripts/experimental.py cron-block` prints for this checkout. They are appended by hand, between their two marker
lines, after saving a copy of the crontab (`crontab -l > crontab.before-circles`); to remove them, delete from the BEGIN
line to the END line. They have to be there before circles is set up: the names and the calendar are then made already,
and desk-export and draft-check take their first marks within a minute or two after it. Nothing they start costs money
or runs contour-label; only `trip-detect` may call a model, once a day at most, and only where the owner turned it on.

| Line | When | What |
|---|---|---|
| `desk-dirty` | every minute | looks at a few files; starts desk-export when something was signed or its last run is 15 minutes old, and draft-check when a text of the owner's waits |
| `names` | twice an hour | the folded names of the main instance's people registry, into `circles/registry/`: without them nothing of the owner's is released |
| `horizon` | twice an hour | the main instance's calendar export, into `circles/calendar/`; it reaches 7 days, and a question about a later day comes without a drafted answer |
| `trip-detect` | daily, 05:50 | with `SUSLIK_TRIP_DETECT=1` only (else nothing): the owner's trips, from that calendar copy and this graph, into `circles/trips-found/`, which the day signer reads (graph-tools/trip_detect.py). One model call a day at most, on the main instance's assistant's subscription (read-only, as desk-llm-proxy), none when nothing changed. It waits for a live call, a graph not loaded and checked (graph-tools healthy), too little disk or memory, and refuses while `circles/trips-found` or `data/graph-subcap` is missing or not this instance's user's. It finds nothing in an event or fact that has no label yet (contour-label) |

- **The main instance's files** are read only inside the one-off container `desk-inputs`, through read-only mounts, with no
  network. The registry is copied into that container's memory before SQLite opens it, so nothing appears beside the
  original.
- **A calendar that could not be read:** that export goes on without an account or a calendar that fails, and then looks
  whole. So `horizon` compares each copy with the last one. While an account is missing, the last copy stays, and after 3
  hours nothing is drafted. While a calendar that had events ahead is missing, the last copy stays for 3 hours; after
  that every day counts as flagged, with the missing calendar's known events still in it, until it is back or the last of
  those events is over. `./install doctor circles` names what is missing. After unlinking an account or removing a
  calendar on purpose, run `python3 scripts/experimental.py accept-calendars`. The first copy has nothing to compare with:
  its line in `circles-jobs.log` has the number of accounts and the events per calendar, to check against the main instance.
- **Limits:** each container has 512 MB without swap and 1 CPU, 15 minutes and a lock of its own; no job makes another
  one wait. A container that outlives its run, or is left from before a restart of the machine, is found by this
  instance's project label and the job's own, and stopped and removed; a run that leaves one counts as failed. Nothing is
  pulled or built, and nothing starts while desk-core is not running, or while memory or disk is below this instance's
  floors.
- **During a live call they go on,** since an answer of the owner's would otherwise wait for the whole call.
  `EXPERIMENTAL_CIRCLES_WAIT_FOR_CALL=on` makes them wait.
- **Whether they work:** `DATA_DIR/circles/jobs/<job>.json` says when each last ran, last succeeded and last failed.
  `./install doctor circles` and the owner's apps show it. A job that cannot even start writes nothing, so its age is
  the alarm. The logs are `DATA_DIR/experimental/circles-jobs.log` and `circles-cron.log`.

**How it starts.** `scripts/experimental.py ship` starts them at every ship, right after the gateway, and starts none
while the profile is off. First it makes their directories, keys and bearers (`scripts/stack-init.py --front-desk`),
which keeps every key that is already there, and then it waits until each service is healthy. Before anything on the
machine changes, the gateway included, it checks that there is room: with every service at its memory cap the machine
keeps `EXPERIMENTAL_MIN_MEMORY_LEFT_GB` (4) available, with up to 3 GB of new images Docker's disk keeps
`EXPERIMENTAL_MIN_DOCKER_FREE_GB` (5) free, and this instance's own disk has `EXPERIMENTAL_MIN_FREE_GB` (8) free. If
not, it stops there. The graph's refresh at the end of ship counts the memory in use at that moment, not the caps:
should everything reach its cap during a refresh, less than that is left for a while. If the front desk cannot start for
another reason (an old Docker, a missing setting), the gateway and the graph are still updated and ship ends with an
error. Until the front desk runs, the gateway answers every one of its routes with 503 `desk_down`, never with an empty
list.

**Setting it up.** In this instance's own checkout: `./install module login circles`, the same command as on a normal
installation. It first says which installation it sets up, and it refuses, before it starts or writes anything, where
circles is not switched on. suslik-connect is off here, so for as long as the command runs, and no longer, a small
service beside it (`circles-setup`, 96 MB) takes the app's enrolment from the gateway and leaves it for the login in the
terminal, which checks it. It needs the front desk's image, which ship brings: nothing is pulled or built. A code lasts
15 minutes. After that, run the command again: the recovery code the app already showed stays good.
With `CIRCLES_ENROL=app` in this instance's settings, the front desk's start (`scripts/experimental.py front-desk`)
also starts `circles-enrol` (the same 96 MB, at the same address) while circles is not set up, so the app sets it up in one tap (docs/modules/circles.md,
"Turn it on in the app"); it ends as soon as circles is set up.

**The asker host.** public-edge is off here. The machine's own front door terminates TLS for the asker name, which is
set on the machine only, and proxies it to desk-edge on the loopback (`EXPERIMENTAL_ASKER_PORT`, default 18794).
desk-edge serves the static page and forces the asker site's headers on `/v1/*`, exactly as public-edge does
(`stack/public/asker-edge.Caddyfile`). The front door keeps the 7-day access log, without query strings. The gateway
reaches desk-core on `desk` while the profile is on.

### Circles: the keyring and the sealed contours (phase 5)

With `SUSLIK_KEYRING=on` the instance runs a fourth service, the keyring (`keyring/`, the circles spec §11): no
network at all, at most 384 MB (a restore needs 256), its own master key and sealed keys in this instance's `DATA_DIR/circles/keyring`, and one Unix
socket per caller under `DATA_DIR/circles/keyring-sock`. `scripts/experimental.py seal`, run from cron right after
`label`, copies the items of the contours the owner locked away (`separate_storage`) into this instance's own sealed
store (`DATA_DIR/circles/sealed`), encrypted under their contours' keys, and checks each copy. This instance's graph is
the main instance's snapshot (`GRAPH_READ_ONLY_COPY`), loaded by a Memgraph that writes nothing to disk (no WAL, no
snapshots) from a read-only mount, so the job refuses `--delete` and removes the sealed items from the copy in memory
only: after `seal`, and after every nightly reload before graph-tools starts (`contour-seal --prune`, run by
`scripts/experimental.py refresh-graph`, which checks the mount first and leaves graph-tools stopped if anything
fails). The pass deletes every sealed fact and conversation, checks that none is left, and marks the copy;
graph-tools serves nothing, on any route or tool, until that mark is there and no sealed item is, and answers "being
prepared" instead. Sealed items are read only through the keyring, by what holds a grant. The people and things they
are about stay, by name, where open items still mention them, but lose the summary and name embedding the graph wrote
from their facts, and so do the sagas holding a sealed conversation and the communities with such a member; one that
only sealed items mention is deleted too, and when the pass cannot tell what a sealed item touched (the copy no longer
holds it) every entity, saga and community loses its summary and embedding. Embeddings are cleared before anything is
deleted, so no vector index keeps them. The pass also drops, with their files, the text indexes nothing on a copy
reads (the conversations', the entities' and the communities'; only Graphiti's own search uses them); recall's index
of facts stays. Its remaining text indexes are on this instance's disk and may keep a deleted text in
their files until they merge them, so `refresh-graph` deletes them before every load and after a failed one: they are
rebuilt from the current main snapshot alone and never hold more than that snapshot, on the same machine, holds in
clear. Nothing backs them up (this instance has no backup; the graph's backup elsewhere copies a snapshot, never these
files). A `seal` with nothing new to seal, on a copy still holding the last pass's mark, leaves it as it is.
graph-tools drops what it cached from the graph before each new pass, and the gateway caches no memory view of a copy
at all (`GRAPH_READ_ONLY_COPY` on it too). The raw-text units of those contours are sealed too, read from the vault
mount, each under the hash of its text, but never deleted: the vault is the main instance's. graph-tools withholds them
instead. Its raw-text index never stores a sealed unit and returns nothing while it holds one or cannot read the sealed
store, so a unit sealed while it serves is gone before any search returns it. Every other reader of the vault in
graph-tools (`vault_search`, and `ask`'s chats, mail, diary, calendar and meetings) sees each note with the lines of its
sealed units blank, and nothing of a note it cannot check or that the labeller never reads (the trash, hidden folders,
`_filtered`). A sealed text is withheld in whatever note it is, so a longer, renamed, moved or copied note does not
bring it back; a note that no longer holds its sealed text is withheld whole until every unit of it is labelled again.
A text nobody has labelled yet is served, as any new item is. **The gateway reads the vault itself** (its notes screen and
note search), and none of this covers that yet: decision D14
has it leave the same parts out, with the files themselves staying in clear. The
sealed store survives the nightly refresh, since it is keyed by the graph's own ids and the hashes of the texts; a
pass after the refresh finds every item already sealed. The master key is escrowed to the owner's recovery key once
the genesis exists (phase 2); this instance has no backup at all. Where an instance is backed up, the keyring's
description (`connectors/platform/keyring`) keeps `keyring.db`, the escrow and the sealed store, and leaves out the
master key in clear, the sockets, the keyring's signing key and its marks.

### Deploying it

The machine never builds an image. The deploy runs from the operator's computer: it reads the `exp-N` release's
`images.lock` (checked against `SHA256SUMS`), pulls each image by digest, streams them to the machine
(`docker save | ssh … docker load`), moves the experimental checkout to the release's commit and starts the three
services. Before anything it refuses to run during a live call on the main instance.

### Rollback

The experimental instance changes nothing of the main one, so rolling it back is deleting it: stop its compose
project (`scripts/stack stop`), remove its containers, networks and images, remove its two directories, its
nightly job and its entry in the front door. To go back one build instead, deploy the previous `exp-N`.
