# Updates

Two kinds of update reach a Suslik server: **Suslik itself**, from a GitHub release, and the
**third-party software** it runs (the assistant's gateway OpenClaw, Caddy, Authelia, CouchDB,
Memgraph, the OS). `scripts/update-check.py` (the daily `update-check` job, `config/jobs.toml`)
watches both and never upgrades anything: a published advisory against a running version alerts
through the health monitor (`scripts/healthcheck.py`), and whatever is merely behind becomes one
"Updates:" line in the Monday summary.

## Suslik: a release onto the server

The server runs the hardened layout (`STACK_LAYOUT=hardened`, `stack/compose.yml`) from a checkout
that is a release plus the server's own commits on top (its skill and script edits). The server
never builds an image: its disk and memory belong to the running assistant. The images are built
on the build machine and streamed to it. One command does all of it, from the dev box:

```sh
scripts/ship-release v1.2.0                  # a release
scripts/ship-release origin/main             # or any commit of origin
scripts/ship-release --dry-run v1.2.0        # print the steps and the hosts; contact nothing
scripts/ship-release --rollback              # back to the images and checkout before the last update
```

The build machine, the server and the server's checkout have no defaults. Each dev box keeps them
in `config/ship.local` (git-ignored; `SHIP_CONFIG` names another file), one `KEY=VALUE` per line:

```sh
SHIP_BUILD_HOST=builder.example
SHIP_TARGET=deploy@suslik.example
SHIP_TARGET_DIR=/srv/suslik
```

The same names in the environment override the file, and `--build-host`, `--target` and
`--target-dir` override both. A run with any of them unset stops before contacting anything and
says which one is missing.
`--build-dir` names the work directory under the build machine's home (`suslik-ship`) and
`--health-timeout` how long to wait for health (600 s). Every remote step is a script
(`scripts/updates/ship-target.sh` on the server, `scripts/updates/ship-build.sh` on the build
machine) sent as `bash -s` with its arguments in front, so neither machine's login shell (zsh)
parses it.

The steps, in order. Anything that fails stops the run there.

1. **Settings** (server). Reads the settings that decide which images exist: `MODULES`,
   `AUTH_MODE`, `OPENCLAW_IMAGE` and the rest of the list in `ship-target.sh`, and the service
   extensions that are on. Refuses any layout but `hardened`. No secret and no path of the server
   leaves it.
2. **Preflight** (server). The checkout must be on a branch with no uncommitted changes. Runs
   `git fetch --tags origin`, then rehearses the rebase of the server's own commits (those on no
   branch of origin and in no tag) onto the release in a throwaway worktree. A conflict stops the
   run here with the conflicting files listed, and nothing on the server has changed. Resolve it
   by rebasing those commits by hand, then run the command again.
3. **Scratch tree** (build machine). `git archive` of the release, unpacked under
   `~/suslik-ship/trees/`. It is removed again when the run ends, whatever the outcome.
4. **Build** (build machine). `scripts/stack build` of the stack's own images for the server's
   settings: hardened layout, `IMAGE_PREFIX=mybot`, tag `latest`. These are the services that have a
   build section and a `mybot/NAME:latest` image. The gateway is never rebuilt: its image is the one
   the server names in `OPENCLAW_IMAGE` (`mybot/openclaw-browser:…`), and its own procedure is
   below. The build machine is shared with other projects' CI, so the build runs in a BuildKit
   builder of its own, capped at 48 GB of memory and 16 CPUs at a low CPU weight, and the client
   runs under `nice`.
5. **Keep the old images** (server). Each running `mybot/NAME:latest` is tagged
   `mybot/NAME:prev`. An image that is already at the new build keeps its `:prev`, so running the
   command twice does not lose the way back.
6. **Stream** (build machine to server). `docker save | gzip | ssh server 'gzip -dc | docker load'`.
   The new images are now `:latest`, but nothing has been restarted yet.
7. **Version tag** (server, releases only). Each image is also tagged `mybot/NAME:vX.Y.Z`.
8. **Rebase and start** (server). The commit before the update is recorded in the checkout's git
   directory (`ship-release-prev-head`). The server's own commits are rebased onto the release,
   then `scripts/stack up -d --no-build` recreates the services whose image or settings changed.
   The stack is never taken `down`, and the data volumes are untouched. If the rebase conflicts
   anyway, it is undone, nothing is restarted, and the run says to use `--rollback`.
9. **Health** (server). Waits until every running service is `running` and none is `starting` or
   `unhealthy`, then prints each one with its image. On a timeout it lists the services that are
   not well and names the rollback command.

### Rollback

`scripts/ship-release --rollback` (with the same `--target` and `--target-dir`) tags every
`mybot/NAME:prev` back as `mybot/NAME:latest`. It moves the checkout back to the commit recorded
before the last update (`git reset --keep`, which refuses to overwrite local changes), runs
`scripts/stack up -d --no-build` and waits for health as above. Use it when step 8 or 9 fails, or
when the new release misbehaves. It only goes back one update: `:prev` holds the images from
before the last one. A release's images stay as `mybot/NAME:vX.Y.Z` on the server, and they can
be tagged `:latest` by hand to return to an older one. A release that migrated stored data may
need the backup restored as well (`scripts/backup.py`).

## What the owner sees: the change log and Settings ▸ Updates

Each release's notes start with **What's new**, the change log people read, grouped as New, Fixed
and Security; the developer list follows under "All changes". `scripts/changelog.py` writes both
(`--user` for the first alone). Its lines come from the merged pull requests (title and description
of each squash commit): `feat` is New, `fix` and `perf` are Fixed, and Security is the `security`
scope, a CVE or "security" in the title, or a `Changelog-Security: <line>` line. CI, tests, chores,
refactors, docs, the landing site and plain dependency bumps are left out. The title loses its type,
scope and PR number and becomes a sentence. A `Changelog: <line>` line in the PR description (the
pull request template asks for it) replaces the title's words, and `Changelog: none` leaves it out.
The repository keeps no CHANGELOG.md: the release is where the notes live.

A server that runs a development build (main, not a release tag) shows **What's new in this build** instead: the
`Changelog:` paragraphs (a line continues until a blank line; `none` is left out) of every commit since the release
under it, or of the last 14 days without one, by day, newest first, in the words the PR wrote
(`scripts/changelog.py --whats-new`). `ship-release` writes it into the checkout's git dir on every deploy
(`.git/suslik-whats-new.json`); the connector reads it, or the same from the checkout's own history. No network.
When the daily check cannot reach the releases because the repository is private or the host is offline, the apps
show no "couldn't check" line: nothing is known to be newer and there is nothing to do.

The daily `update-check` keeps, for the running release and each newer one (at most ten), that
change log in `update-status.json` (`components.suslik.releases`), from the release tags' commits;
a missing tag is fetched from origin alone. The apps read it in **Settings ▸ Updates** through
`GET /api/v1/updates` (suslik/docs/API.md "Updates"; `scripts/updates_view.py` in suslik-connect):
"running vX, latest vY", What's new for every release in between, when it last checked, and the
app's own version against the newest build this server offers.

### Update now (designed, not built)

The server never builds, and a public server has no build machine of its own, so an update started
from the app has to pull. The plan: a signed step-up request from the app (`update.apply`, like
`connector.on`) that suslik-connect runs. It downloads the release's `images.lock`, pulls each image
by digest through the Docker proxy, tags the running images `:prev`, rehearses and then rebases the
server's own commits onto the tag (as `ship-release` does), runs `scripts/stack up -d --no-build`,
waits for health and puts `:prev` back if health fails, reporting its steps for the app to poll.
It needs the images.lock pull path proven on a fresh install first. Until then
`updateNow.available` is false, and `scripts/ship-release` (built on the build machine, streamed)
stays the way to update.

## Third-party software

`python3 scripts/update-check.py --print` shows each component's running and newest version, the
advisories against it, and whether it drifted from the version the tree pins.

- **OpenClaw (the gateway)**: on the older layout `scripts/updates/openclaw.sh` (plan, backup,
  apply, verify, rollback) and the self-administration service run it. On the hardened layout the
  gateway image is `OPENCLAW_IMAGE`, built and named by hand. Neither `scripts/ship-release` nor a
  Suslik release changes it.
- **Pinned images** (Caddy, Authelia, CouchDB, Memgraph, the Python base): their versions and
  digests are pinned in `stack/compose.yml` (`python3 scripts/pins.py list`), so they move with a
  Suslik release: change the pin in a pull request, then ship the release.
- **The OS**: unattended-upgrades applies security updates. The check alerts when it is off,
  when security updates have been pending for more than three days, and when a reboot is due.
