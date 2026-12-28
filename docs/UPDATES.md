# Updates

Two kinds of update reach a Suslik server: **Suslik itself**, from a GitHub release, and the
**third-party software** it runs (the assistant's gateway OpenClaw, Caddy, Authelia, CouchDB,
Memgraph, the OS). `scripts/update-check.py` (the daily `update-check` job, `config/jobs.toml`)
watches both and never upgrades anything: a published advisory against a running version alerts
through the health monitor (`scripts/healthcheck.py`), and whatever is merely behind becomes one
"Updates:" line in the Monday summary.

## Channels: stable and upstream

Every release is on one of two channels, and the GitHub release kind says which:

- **upstream**: main, once its nightly full run passed (`test.yml`'s `upstream` job runs
  `release-draft.yml` with `upstream=true`): the server's images by digest, `images.lock`, `setup.sh` and the setup
  page, as for any release, published as a **pre-release** that never becomes "latest". Its images can be pulled
  without a login, as the apps' upstream builds can be downloaded. Only what changed is built:
  an image, the Telegram tools or the setup page's gate whose inputs are those of an earlier build is reused
  (docs/DEVELOPMENT.md). The apps do the same for every build of their main branch.
- **stable**: changes only when the owner says. **Promote to stable** (`promote.yml` in each repository, `gh
  workflow run promote.yml`, optionally `-f tag=vX.Y.Z`; the newest upstream build by default) turns an upstream
  build that is already published into a full release and "latest". Nothing is built again: the bytes that ran
  upstream are the stable ones. v1.0.0 is the first stable release.

The branches `upstream` and `stable` of `jagajaga/suslik` are the commits the two channels run. The workflows move
them once a build is published or promoted; nobody commits to them.

Before an upstream build is published, `scripts/promote_images.py` checks its `images.lock` against `SHA256SUMS`
and copies just those digests to `ghcr.io/jagajaga/suslik/images:<service>-vX.Y.Z`, the one public package of both
channels. It belongs to this repository, whose workflow made it, so it is public and writable without any setting.
Promotion does the same again, for a build published before that; dispatch it on `main` with a version newer than
stable. The original build packages stay private. Each tag and digest must serve the locked manifest anonymously before
the release is published or becomes latest. If a copy or check fails, the selected images already copied may be public.
Fix the failure and rerun the same workflow. Releases up to v1.0.1563 have their images in the older
`ghcr.io/jagajaga/suslik-stable`, which stays for them and gets nothing new.

The public links follow stable: `releases/latest` and its downloads, `setup.sh`, the setup page, the landing page's
download buttons and new installs. A server chooses with `UPDATE_CHANNEL` (`stable` by default): `./install set
UPDATE_CHANNEL=upstream`, or the apps' **Settings ▸ Updates ▸ Update channel**, which sets the same through the
connector. It decides:

- the nightly automatic update of a release install (`scripts/auto_update.py`): stable takes
  `releases/latest/download/setup.sh`, upstream the newest published release's;
- the daily check (`scripts/update-check.py`) and Settings ▸ Updates: "latest" is the newest release of the channel;
- the app builds the server offers its apps (`suslik/src/app-releases.js`): pre-releases are taken only on upstream,
  so the Mac appcast and the Android update follow the server's channel. Switching back to stable never takes an app
  or a server back to an older build: it waits until stable passes it.

A server run from a git checkout and updated with `scripts/ship-release origin/main` is upstream by nature; set its
channel to upstream too, so its apps follow.

A third channel, **experimental**, is not a setting of a normal server but a separate instance and separate apps
beside it: [CHANNELS.md](CHANNELS.md).

## Suslik: a release onto the server

The server runs the hardened layout (`STACK_LAYOUT=hardened`, `stack/compose.yml`) from a checkout
that is a public commit (a release or main) plus its own declared changes, uncommitted (below, "Your own
changes"); nothing else. The server
never builds an image: its disk and memory belong to the running assistant. The images are built
on the build machine and streamed to it. One command does all of it, from the computer you work on:

```sh
scripts/ship-release v1.2.0                  # a release
scripts/ship-release origin/main             # or any commit of origin
scripts/ship-release --dry-run v1.2.0        # print the steps and the hosts; contact nothing
scripts/ship-release --rollback              # back to the images and checkout before the last update
```

The build machine, the server and the server's checkout have no defaults. Each computer that runs it keeps them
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
2. **Preflight** (server). The checkout must be on a branch and be exactly a public commit plus its
   declared changes (`scripts/patches.py check`): a local commit, or an edit outside the list, stops
   the run here. Runs `git fetch --tags origin` (the release must be on a branch of origin), then fits
   each declared change onto the release in a throwaway tree and runs its tests there
   (`scripts/patches.py plan --test`). A change that conflicts, or whose tests fail there, stops the
   run with nothing changed and the update **waits**: the apps' Settings ▸ Updates name the change,
   and the owner chooses to update without it or to have the assistant rework it.
3. **Scratch tree** (build machine). `git archive` of the release, unpacked under
   `~/suslik-ship/trees/`. It is removed again when the run ends, whatever the outcome.
4. **Build** (build machine). `scripts/stack build` of the stack's own images for the server's
   settings: hardened layout, `IMAGE_PREFIX=mybot`, tag `latest`. These are the services that have a
   build section and a `mybot/NAME:latest` image. The gateway is never rebuilt: its image is the one
   the server names in `OPENCLAW_IMAGE` (`mybot/openclaw-browser:…`), and its own procedure is
   below. The build runs in a BuildKit builder of its own with a memory and CPU cap and a low CPU
   weight (`scripts/updates/ship-build.sh`), and the client runs under `nice`, so a build machine
   that does other work too keeps doing it.
5. **Keep the old images** (server). Each running `mybot/NAME:latest` is tagged
   `mybot/NAME:prev`. An image that is already at the new build keeps its `:prev`, so running the
   command twice does not lose the way back.
6. **Stream** (build machine to server). `docker save | gzip | ssh server 'gzip -dc | docker load'`.
   The new images are now `:latest`, but nothing has been restarted yet.
7. **Version tag** (server, releases only). Each image is also tagged `mybot/NAME:vX.Y.Z`.
8. **Move and start** (server). The commit before the update and the list of changes are kept in the
   checkout's git directory (`ship-release-prev-head`, `ship-release-prev-patches.tar`). The declared
   changes come off the files, the checkout moves to the release, and they go on again
   (`scripts/patches.py lift`, `lay`): a change the release now contains is retired and recorded, one
   whose lines moved is merged three ways and stored as it now applies. Then
   `scripts/stack up -d --no-build` recreates the services whose image or settings changed (and a
   declared change to graph-tools is built into its image here). The stack is never taken `down`, and
   the data volumes are untouched. If a change conflicts anyway, nothing is restarted, and the run
   says to use `--rollback`.
9. **Health** (server). Waits until every running service is `running` and none is `starting` or
   `unhealthy`, then prints each one with its image. On a timeout it lists the services that are
   not well and names the rollback command.

### Rollback

`scripts/ship-release --rollback` (with the same `--target` and `--target-dir`) tags every
`mybot/NAME:prev` back as `mybot/NAME:latest`. It takes the declared changes off, moves the checkout
back to the commit recorded before the last update (`git reset --keep`), puts the list of changes from
before the update back and lays it again, runs
`scripts/stack up -d --no-build` and waits for health as above. Use it when step 8 or 9 fails, or
when the new release misbehaves. It only goes back one update: `:prev` holds the images from
before the last one. A release's images stay as `mybot/NAME:vX.Y.Z` on the server, and they can
be tagged `:latest` by hand to return to an older one. A release that migrated stored data may
need the backup restored as well (`scripts/backup.py`).

## A server made by the setup page

A server set up from the setup page (or by `setup.sh` by hand) has no git checkout and no build machine.
The newer release's `setup.sh` updates it in place: `curl -fsSL
https://github.com/jagajaga/suslik/releases/download/v<new version>/setup.sh | sudo sh -s -- update`.
It replaces only the release's own files (the tarball's `MANIFEST.sha256` lists them with their
hashes), pulls the new images by digest before anything restarts, refuses a release file changed on
the server, keeps the replaced files for `sudo python3 /opt/suslik/scripts/update_release.py
--rollback` (one step back), and recreates every container. Steps and what it keeps:
[INSTALL.md](INSTALL.md#updating-a-server-made-by-the-setup-page). Update now in the apps (below) is still
designed, not built.

## Your own changes

Every installation runs the public code. What it adds of its own lives in its data folder and loads on top:

- **Extensions first.** Skills (`OWNER_SKILLS_DIR`, default `<assistant home>/owner-skills`, loaded besides the
  checkout's and read-only for the assistant), modules (`docs/modules/owner-modules.md`), prompts, rules, settings
  and schedules are data, never edits to the checkout. Self-admin puts a change there when it can.
- **Local code changes, as a declared list.** A real code change (self-admin's `code.apply`, approved by the owner)
  is never a commit. It is a numbered patch in the data folder, `<state>/patches/NN-slug.patch` with
  `NN-slug.json` (title, the reason, when, which proposal), applied in order to the files of the public commit and
  left uncommitted (`scripts/patches.py`). The checkout's HEAD stays a public commit.
- **On every update** each change is fitted onto the new release (above): it applies and its tests pass (kept), the
  release already contains it (retired automatically, and recorded), or it conflicts or its tests fail (the update
  waits: "update waiting: change X conflicts"). The owner then chooses in the apps: **Update without it** (it stays
  until the update, then is left out and recorded) or **Ask Suslik to rework it** (a new chat asks the assistant for a
  reworked change for the new release; it is a self-admin proposal like any other, approved with the owner's code,
  and kept beside the old one until the update uses it). The server keeps that he asked, and when the reworked
  version is ready, so every device shows the same.
- **Visible.** Settings ▸ Updates shows "N local changes" and each one's state: applied, in the release now
  (retired), blocks the update, or left out at the next update. The health monitor is yellow while a change holds
  an update back, and red for drift: an edit to a tracked file or a commit outside the list (`scripts/patches.py
  check`, `patches:drift`). `ship-release` and self-admin refuse to work on a checkout with drift.
- There is no "send upstream" button: to share a change, fork the repository and open a pull request.

The OpenClaw upgrade does not commit either: the version it runs is a setting (`OPENCLAW_IMAGE`).

## What the owner sees: the change log and Settings ▸ Updates

Each release's notes start with **What's new**, the change log people read, grouped as New, Fixed
and Security; the developer list follows under "All changes". `scripts/changelog.py` writes both
(`--user` for the first alone). Its lines come from the merged pull requests (title and description
of each squash commit): `feat` is New, `fix` and `perf` are Fixed, and Security is the `security`
scope, a CVE or "security" in the title, or a `Changelog-Security: <line>` line. CI, tests, chores,
refactors, docs, the landing site and plain dependency bumps are left out. The title loses its type,
scope and PR number and becomes a sentence. A `Changelog: <line>` line in the PR description (the
pull request template asks for it) replaces the title's words, and `Changelog: none` leaves it out.
The repository keeps no change log file: the release is where the notes live.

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
by digest through the Docker proxy, tags the running images `:prev`, fits and then moves the
declared changes onto the tag (as `ship-release` does), runs `scripts/stack up -d --no-build`,
waits for health and puts `:prev` back if health fails, reporting its steps for the app to poll.
It needs the images.lock pull path proven on a fresh install first. Until then
`updateNow.available` is false, and `scripts/ship-release` (built on the build machine, streamed)
stays the way to update.

## Third-party software

`python3 scripts/update-check.py --print` shows each component's running and newest version, the
advisories against it, and whether it drifted from the version the tree pins.

- **OpenClaw (the gateway)**: on the older layout `scripts/updates/openclaw.sh` (plan, backup,
  apply, verify, rollback) and the self-administration service run it. On the hardened layout the
  self-administration service runs it too (`openclaw.update`, and an approved image patch's `code.apply`),
  with the image built on a build machine: see "The OpenClaw image on the hardened layout" below. The
  gateway image is the setting `OPENCLAW_IMAGE`. Neither `scripts/ship-release` nor a Suslik release
  changes it, and neither does `./install` or `scripts/stack build`.
  No build may put an older OpenClaw under the gateway's image than the state was written by, or a
  version in a tag that the image does not hold (`scripts/openclaw_version.py`). The version an image
  holds is read from the image (upstream's `org.opencontainers.image.version` label); the state's is
  the highest of `meta.lastTouchedVersion` in `openclaw.json`, `openclaw-version.json` in the
  assistant's home (the OpenClaw update writes it when it switches), the self-administration update's
  status, and the image the gateway runs. `scripts/stack` checks every build that may replace the
  gateway's image and, on a refusal, puts the old image back under the name and fails;
  `./install doctor` flags a gateway older than its state.
- **Pinned images** (Caddy, Authelia, CouchDB, Memgraph, the Python base): their versions and
  digests are pinned in `stack/compose.yml` (`python3 scripts/pins.py list`), so they move with a
  Suslik release: change the pin in a pull request, then ship the release.
- **The OS**: unattended-upgrades applies security updates. The check alerts when it is off,
  when security updates have been pending for more than three days, and when a reboot is due.

## The OpenClaw image on the hardened layout

The server never builds the gateway's image: building OpenClaw from source with the image's patches
takes a machine's worth of memory and CPU for many minutes. A build machine does it, and the server
holds no credential for it.

- **The setting.** `OPENCLAW_IMAGE` is a line of `config/instance.env`, the file `scripts/stack` and the
  self-administration service both read and write. A line in `.env` wins over it, so keep it in one
  place: move it out of `.env` when switching an installation to this path.
- **The images kept.** Each image is a few GB, so a run removes the image it built when it is done
  with it: a rehearsal's, one that never went live, one that was rolled back. After a good update only
  the new image and the one before it stay; the one before it is named in `OPENCLAW_IMAGE_PREVIOUS`
  for a rollback. The docker proxy lets these removes through and nothing more: only
  `mybot/openclaw-browser` images no container uses, never `OPENCLAW_IMAGE` or
  `OPENCLAW_IMAGE_PREVIOUS`, never forced (docs/SECURITY.md).
- **The broker** (`scripts/updates/openclaw-build-broker`, on the server). The build machine's key is
  in the server user's `~/.ssh/authorized_keys` as
  `command="<checkout>/scripts/updates/openclaw-build-broker",restrict ssh-ed25519 AAAA... build-worker`,
  so it can only ask for the next request, fetch its build inputs (the Dockerfile, `build.sh`, the
  patches and the patch rules: no setting, no secret, no state), export the one image a request takes
  Chromium from, hand back the image it built (loaded only when it is exactly the image asked for and
  holds the version asked for) and the result.
- **The worker** (`scripts/updates/openclaw-build-worker SERVER`, on the build machine), every minute
  from a timer, as a user of its own that may use Docker. It builds with `openclaw-browser/build.sh` in
  a BuildKit builder with capped memory and CPU, under `nice`. Asking is its heartbeat: without one in
  the last 15 minutes the server refuses to start an update ("no build machine").
- **The run.** `openclaw.update` (and an approved image patch) starts the run in the scheduler
  (`docker exec -d`), which writes the build request, waits for the image, rehearses it on a copy of
  the state with no network, waits for a quiet moment, switches with `scripts/stack up` and checks, and
  puts the old image and setting back on any failure: the same steps as on the older layout.

