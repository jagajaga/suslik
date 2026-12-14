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

1. Once a day (and by hand), CI merges `main` into `experimental` in a scratch branch, with a merge commit:
   never a rebase, never a force push, so the history the features are built on stays put.
2. If the merge conflicts, nothing moves: an issue names the conflicting files, and someone resolves them in a
   pull request onto `experimental`.
3. If it merges cleanly, the full test run checks the merged commit, exactly as it checks a pull request.
   Only when it passes does `experimental` move to that commit (a fast forward). If `experimental` moved in the
   meantime, the next day's run starts over.

## CI per channel

| Event | What runs | What is published |
|---|---|---|
| pull request (onto `main` or `experimental`) | `test.yml`: lint, guards, tests, the changed images built and scanned | nothing |
| push to `main` | `test.yml` in full | upstream: the release-draft build as a pre-release `vX.Y.Z` (never latest) |
| `promote.yml` by hand | nothing is built | stable: an upstream build becomes the full release, latest |
| push to `experimental` | `test.yml` in full, then `experimental.yml` | experimental: every image of the stack for linux/amd64, scanned and pushed by digest, and a pre-release `exp-N` with `images.lock`, `images.inputs` and `SHA256SUMS` (no setup page, no tarball: nobody installs an experimental build from scratch) |
| daily | `experimental.yml` | `main` merged into `experimental`, as above |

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
`DATA_DIR/circles/labels`, keyed by each fact's and conversation's own id and the hash of its text. A snapshot
reload keeps those ids and texts, so the labels survive the nightly refresh. There is no scheduler here, so
`scripts/experimental.py label` runs one pass of contour-label: only where circles is on (`SUSLIK_CIRCLES_DIR`),
never during a live call on the main instance, only with a loaded graph, and only while the disk floors and the
memory left to the main instance hold. Each pass is capped (`CONTOUR_LABEL_RUN_USD`, `CONTOUR_LABEL_DAY_USD`) and is
quiet when nothing changed. Run it from cron right after `refresh-graph`, and every 10 minutes during the day, so
that "Suggest my contours" in the apps gets its answer within minutes.

### Circles: the front desk

Circles phases 2 and 3 (people ask the owner's Suslik by link, and every answer is one the owner signs) add five
services and an edge. None runs on an experimental instance until its own settings switch them on deliberately, with
`COMPOSE_PROFILES=experimental-circles`. `scripts/stack` takes only `experimental-*` profiles from that setting, and
only on an experimental instance. The services are desk-gate, desk-core, desk-llm, desk-llm-proxy and desk-egress,
plus desk-edge. The run-on-demand jobs (desk-export, the day signer, draft-check) stay off: no `up` starts them.

What it costs when on:

- **Memory:** caps of about 1.5 GB in all, with no swap: desk-gate 256 MB, desk-core 512 MB, desk-llm 192 MB,
  desk-llm-proxy 256 MB, desk-egress 128 MB, desk-edge 64 MB. The kernel takes them first if the machine runs out.
- **CPU:** caps of 2.75 cores in all.
- **Disk:** a few MB in this instance's own `DATA_DIR/circles`. Nothing lives in its Memgraph.
- **Money:** one model call per question that allows it, on `DESK_LLM_API_KEY`. With no key there are no calls.

**The asker host.** public-edge is off here. The machine's own front door terminates TLS for the asker name, which is
set on the machine only, and proxies it to desk-edge on the loopback (`EXPERIMENTAL_ASKER_PORT`, default 18794).
desk-edge serves the static page and forces the asker site's headers on `/v1/*`, exactly as public-edge does
(`stack/public/asker-edge.Caddyfile`). The front door keeps the 7-day access log, without query strings. The gateway
reaches desk-core on `desk` while the profile is on.

### Federation: Suslik to Suslik

Circles phase 4 (two Susliks paired by their owners talk over MLS; docs/CIRCLES.md §10) adds fed-signer, federation
and an edge. None runs until the instance's own settings add `experimental-federation` to `COMPOSE_PROFILES`, beside
`experimental-circles`: federation reads the chains the front desk keeps and goes out only through its desk-egress.
The instance also needs `federation` in its `MODULES` (so `scripts/stack-init.py` makes its directories and bearers)
and its own `FEDERATION_PUBLIC_NAME`, set on the machine only.

What it costs when on:

- **Memory:** caps of 704 MB in all, with no swap: fed-signer 128 MB, federation 512 MB, fed-edge 64 MB. The kernel
  takes them first if the machine runs out.
- **CPU:** caps of 1.5 cores in all.
- **Disk:** a few MB in this instance's own `DATA_DIR/federation`.
- **Money:** none. Federation makes no model calls.

fed-signer has no network. Its root key is this instance's own, on a Docker volume of this compose project; the copy
the backup takes is sealed to this instance's recovery key (`DATA_DIR/federation/root-sealed`).

**The federation name.** public-edge is off here. The machine's own front door terminates TLS for
`FEDERATION_PUBLIC_NAME` and proxies `/federation/*` to fed-edge on the loopback (`EXPERIMENTAL_FEDERATION_PORT`,
default 18795). fed-edge serves `/federation/v1/*` with the 64 KB body cap and the forced headers, and 404 for
everything else, exactly as public-edge's federation routes (`stack/public/federation-edge.Caddyfile`). Federation
answers nothing outside `/federation/v1/`, so its name may be the instance's own Suslik name, split by path; an invite's
landing page (`/peer`) is the gateway's. The front door's block, with the instance's name in place of the placeholder:

```
suslik.example.org {
	handle /federation/* {
		reverse_proxy 127.0.0.1:18795
	}
	handle {
		reverse_proxy 127.0.0.1:18793
	}
}
```

### Deploying it

The machine never builds an image. The deploy runs from the operator's computer: it reads the `exp-N` release's
`images.lock` (checked against `SHA256SUMS`), pulls each image by digest, streams them to the machine
(`docker save | ssh … docker load`), moves the experimental checkout to the release's commit and starts the three
services. Before anything it refuses to run during a live call on the main instance.

### Rollback

The experimental instance changes nothing of the main one, so rolling it back is deleting it: stop its compose
project (`scripts/stack stop`), remove its containers, networks and images, remove its two directories, its
nightly job and its entry in the front door. To go back one build instead, deploy the previous `exp-N`.
