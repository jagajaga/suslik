# Working on the code

Everything CI checks can be run on your own machine with the same commands. You need
`docker`, `git`, `make` and `python3` (3.11 or newer).

## Three tiers

A change is checked three times, each tier slower and wider than the one before:

1. **Before every push, on your machine: `scripts/ci-local`** (seconds to about two minutes).
   It takes the files changed since the merge base with the pull request's base branch
   (with none open, or no network, the nearer of `origin/main` and `origin/experimental`; the
   first line says which and why, and `CI_LOCAL_BASE` names another), uncommitted edits included,
   asks CI's planner
   (`scripts/ci-changes.py`) what they touch, and runs only what can see them: ruff, the
   vocabulary, pins, docs and workflows checks, the language pack's test, gitleaks on the
   branch's commits, the pytest files and node tests that name or import a changed file, and the
   tests that walk the whole tree, within a time budget. It needs Python and node, never Docker. The first line is the
   verdict, then each failing test with its first error lines; the full log is in
   `.git/.../ci-local/last.log`. The pre-push hook runs it: `scripts/ci-local --install-hook`
   once per clone (all its worktrees share the hook; the hook that was there keeps running
   first). A failure stops the push. A failure your branch did not cause: push with
   `CI_LOCAL_SKIP='<why>'` set; the reason is logged for the owner (`.git/ci-local-skips.log`).
2. **On every push to a pull request, and to `main` and `experimental`: the gate (the fast tier), check
   "CI verdict", the one check a merge waits for** (about three minutes,
   on runners kept for it). Lint with shellcheck and actionlint, the publish guards, gitleaks on
   the new commits, and, on Python 3.12, every unit test but the mutant files (three shards `g1/3`..`g3/3` of eight
   pytest processes each) plus the mutant files of the sources the pull request changes that take three
   minutes or less (shards `m1/n`..; the longer ones run in the full tier and nightly). It plans from
   the whole pull request's diff, not only the last push. A docs or landing-page change alone runs
   only the tests that read it; a change to what every test loads (`tests/conftest.py`, the locks)
   runs all eight usual shards. A push to `main` or `experimental` whose tree a pull request's gate
   passed already (the merge commit it tested, when the base did not move since) runs nothing again.
   The suites of what the change touches that take about two minutes run beside them: `make compose`,
   Go, the gateway, the meetings service, the landing page, the setup-e2e harness. What else it
   needs (the setup page's gate and browsers, the install, the images) runs nightly, and the
   verdict names it.
3. **The full tier, check "full verdict"**: everything (both Pythons, every mutant file, compose,
   Go, the images, the setup page's gate build and browsers, the landing page, the install). It runs
   once a night on `main` and on `experimental` (main's schedule starts experimental's), and on a
   pull request only when given the label `full-ci` by hand; it never decides a merge. The upstream
   build and the experimental build follow a green nightly run. A later push cancels both tiers'
   runs of the heads before it and takes the label off again, unless the label was put on after the
   push. A merge waits for a green **CI verdict** (the gate) of the head:
   `gh pr merge --squash --match-head-commit <sha>`. A cancelled run has no verdict ("no verdict
   (cancelled)"), never a red one.
4. **A red nightly run holds its branch** (`scripts/ci-nightly.py`, the job "nightly alarm"). It
   opens an issue "Nightly run red: BRANCH" (label `nightly-red`) for the owner, naming the
   failing tests and the merges since the branch's last green night. It also opens a pull request
   that reverts those merges (label `nightly-fix`, with a gate run of its own); when they change a
   workflow file, which the run's token may not push, the issue gives the commands instead. Until
   a nightly run is green again, the gate fails every pull request into that branch except one
   labelled `nightly-fix`: the revert, or a fix you label so (then re-run its verdict job). A red
   night runs again the green verdicts of the pull requests already open, so they turn red too.
   The next green night closes the issue and the revert pull request, and runs the verdicts it held again.

`scripts/ci-local --plan` prints what it would run, and `--json` the report as JSON.

## The checks

```
python3 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements-dev.txt

make lint          # pins, ruff, shellcheck, actionlint
make test          # unit tests (pytest; node --test when node is installed)
make compose       # docker compose config for each profile, each pair, all but one (COMPOSE_ALL=1: every combination)
make ci            # the three above: what a pull request must pass

python3 scripts/docs_check.py [--write]   # the docs match the code (part of make test; --write regenerates its tables)
make guard         # only the guard tests: public-tree export with gitleaks, pins, licences
make test-clean    # the unit tests on the committed tree in clean python 3.11 and 3.12 containers
make go            # the Go tools: modules verify, vet, tests, one amd64 build
make go-proof      # the Go tools for both architectures, built twice offline: the same bytes (nightly, releases)
make setup-page    # the setup page: re-check the gate's proofs, build gate.wasm, test and build the page (needs lake, node)
make e2e           # the from-scratch install test, quick profile (about 15 minutes)
make e2e-full      # ... with the media, sync and Google modules and domain mode
```

`make` only forwards to `scripts/dev`; `scripts/dev` with no argument lists the commands.
shellcheck and actionlint run from pinned images when they are not installed, so nothing but
the Python packages above is installed on your machine.

In CI a merge waits for one check, **CI verdict** (`test.yml`, the gate of tier 2 above), which passes
when every job that ran passed. `scripts/ci-changes.py` decides which jobs a pull request needs from the
files it changes and lists them in the run's summary; a change of docs runs the guards, lint and,
in one job, only the unit tests that read the changed docs; a change of the landing page (`site/`)
alone runs no unit test, only its own tests and a look at it in Chromium at three widths.
`PYTEST_SHARD=2/8 make test` runs one shard on your machine.

| Workflow | Runs | When |
|---|---|---|
| `test.yml` | `make lint`, `make guard` (the public-tree export and its gitleaks scan, pins, licences), gitleaks on the new commits | every push and pull request |
| | `make test` in eight shards, on Python 3.12, and 3.11 too on `main` and when the locked requirements changed, with a scratch Memgraph | every push and pull request but those of docs and `site/` alone |
| | `make compose`, `make go`, the `suslik.yml` suites, `make setup-page` (`setup.yml`), the landing page (`site`), the `install.yml` quick install, an amd64 build and Trivy scan of each changed image | pull requests that touch them (`scripts/ci-changes.py`); every push to `main` |
| | the setup page's screenshots: the screens a change draws | pull requests and pushes to `main` that touch the page |
| | every screen of the setup page, at every width; `scripts/pins.py verify` (did a pinned tag move upstream?); `make go-proof`, whose tools a release reuses for the same sources | nightly |
| `install.yml` | `make e2e` | from `test.yml` (above) |
| | `make e2e-full` | from `test.yml`'s nightly run, and on a release tag |
| `images.yml` | every image the stack builds, for amd64 and arm64, with a Trivy scan | pushes to `main` that touch an image, nightly, release tags |
| `release-draft.yml` | builds every asset of a release once (the gate, the setup page, the server tarball, `setup.sh`, `SHA256SUMS`) and publishes a pre-release or leaves a draft | by hand |
| `release.yml` | the release notes from the commit subjects; never touches assets | a tag `vX.Y.Z` |
| `setup-e2e.yml` | the setup page for real, in a dedicated cloud test project (`tests/setup-e2e/`) | on a schedule and by hand, from `main`, in the `setup-e2e` environment |
| `setup-e2e-sweep.yml` | deletes whatever a killed `setup-e2e` run left in the test project | every 2 h |
| `dependabot-licences.yml` | regenerates `THIRD_PARTY_LICENSES.md` on a Dependabot pull request | Dependabot pull requests |
| `circles-e2e.yml` | the circles front desk end to end on the CI server: real images, a recording stand-in for the model provider behind desk-egress, the listening-socket table (`tests/e2e/circles_run.py`); not a required check until the front desk's pull requests are merged | pushes to the scratch branch `e2e/circles-p2-scratch`, and by hand |
| `cla.yml` | the contributor licence check (dormant until switched on) | pull requests |

### Runners

While the repository is private, no job runs on GitHub-hosted runners: every job runs on
self-hosted runners on the project's CI build server (label `suslik-linux`), and only for this
repository's own branches, never for a fork's pull request (`scripts/check_workflows.py`). The
runners share one user and one Docker daemon, so each job names its containers by run, prunes
nothing, and keeps its buildx builder, virtualenv, pip cache, Playwright browsers, elan and zbar in
its own `RUNNER_TEMP`, never in the shared home; `tests/test_workflows.py` and
`tests/test_ci_containers.py` fail when a workflow does otherwise. The install test pulls Docker
Hub images through a pull-through mirror kept in the job's cache.

The box has 20 cores and other tenants (another project's runners, long proofs), and one busy hour of
this repository alone once asked for 150 to 200 runnable threads (a load of 100 to 180; 14 Dec 2026),
so the jobs share it by these rules:

- **Slices.** The runners run in `ghr.slice`; a browser (Playwright) in `ghr-browsers.slice`, the
  Android runners in `ghr-android.slice`, every other container a job starts in `ghr-jobs.slice`
  (`docker run --cgroup-parent ...`), each container with a cap on its cores (`--cpus`). Docker's
  default place, `system.slice`, is outside all of these. The one exception is a job's buildx
  builder: buildx sets a cgroup parent only on a cgroupfs daemon, so the builder stays in
  `system.slice`, held to 6 cores by a CPU quota (`driver-opts`). A browser draws with Mesa's
  software GL, which starts a thread per core of the box unless `LP_NUM_THREADS` says otherwise.
- **Browsers never run on the box itself.** Chromium drops the requests it has waiting, localhost's
  too, whenever a network interface it sees comes or goes (`net::ERR_NETWORK_CHANGED`), and every
  container another job starts or stops does that. A job runs its browser in the Playwright image;
  tests that need no network run through `scripts/ci-offline-browser.sh`, with only their own
  loopback and `/tmp` in memory (the box's disk is shared, and its syncs are slow under load).
- **Slots** (`scripts/ci-slot.sh`): two browser runs at a time (`setup-browsers`: a setup suite or
  the setup page's e2e harness), three heavy builds (`build`: the go tools, the install test, each
  image build), three Android emulators. A waiter of a lower rank goes first: main's and a release's
  builds (rank 3) before pull requests' (5), the nightly ones (7) last.
- **The box's own settings**, made by hand on the box (systemd units in `/etc/systemd/system`):

  | Unit | Setting | Why |
  |---|---|---|
  | `ghr.slice` | `CPUWeight=400`, `MemoryMax=52G` | this project's CI before the box's other tenants (`system.slice`, `user.slice`: 100 each) |
  | `ghr-browsers.slice` | `CPUWeight=2000` | screenshots and the harness have time limits |
  | `ghr-android.slice` | `CPUWeight=2000` | the emulators' boots have time limits |
  | `ghr-jobs.slice` | `CPUWeight=1000` | the job containers do the job's work; each is capped by `--cpus` |
  | `ghr-*-suslik-N.service` | `Slice=ghr.slice`, `Nice=0` | the runners |

  A container may name a slice that has no unit file: systemd then makes it with default
  settings (`CPUWeight=100`), so a new slice gets its unit file here and on the box together.

### Tests

`pytest` runs against an invented installation (`tests/fixtures/instance.env`, "Alex
Example") and never reads `config/instance.env`. Tests marked `live` need a real
graph and are deselected by `pytest.ini`. A few tests skip themselves when what they compare
with is not there (a real `config/instance.env`, a scratch Memgraph named by
`PEOPLE_GRAPH_TEST_BOLT`); `make test-clean` and CI provide the Memgraph.

CI splits the unit tests into shards by each file's seconds (`tests/conftest.py`). The nightly
full run times every file. Every later run deals by the median of the last three complete
nights, which the plan reads once and hands to every shard (`scripts/ci-weights.py`). Where
a file has no measured time (a new file, a fork, a laptop), `tests/shard-weights.json`
gives it. The nightly run's summary lists the files that are more than 30% off that json:
refresh the json from it now and then.

A shard runs once for the same code. When it passes, it leaves a mark in the cache named by the
tree, Python, shard, test list and weights, and a later run with the same five skips it. When the
label `full-ci` comes while the push's fast run is still at all eight shards, the full tier waits
for them on a quick runner (`scripts/ci-shards-once.py`) and then runs only those without a mark:
a shard that failed, was cancelled or ran for another merge of the pull request runs again. A
shard in which a test passed only on its retry leaves no mark.

Write paths relative to the checkout and container names through `COMPOSE_PROJECT_NAME`; an
installation's own values belong in `config/instance.env`, not in tracked code.

### Flaky tests

One flaky test must not fail a whole run, and a real failure must still fail it
(`scripts/ci-quarantine.py`, which pytest, `node --test` and the setup page's Playwright suite all
go through):

- **Quarantine.** A test listed in `tests/quarantine.yml` still runs in CI, but its failure is
  reported (the log, the job's summary, a warning on the run) instead of failing the job. Every
  entry has a reason, a date and a link to an issue or the failing job, and
  `tests/test_ci_quarantine.py` fails once an entry is more than 14 days old: fix the test and
  remove the entry, or renew it with a new date and what was learned.
- **One retry, in the full tier only.** With `SUSLIK_TEST_RETRIES=1` a failed test runs once more;
  one that passes then is reported as flaky in the job's summary, never passed silently. Without
  it (a laptop, the fast tier) nothing runs twice.
- **Finding them.** `scripts/ci-flakes.py --days 3` reads CI's recent runs through `gh api` and
  lists the tests that failed and then passed on the same commit, or failed on some runs only,
  with proposed entries for the list. It never edits the list: a person reads the evidence and
  adds what holds.

On a laptop quarantine is off (`SUSLIK_QUARANTINE=1` turns it on), so a failure is a failure.

### Lint

`ruff.toml` selects mistakes only (syntax errors, undefined names, comparisons that cannot be
meant). There is no formatter and no style rule: do not reformat files you are not changing.
`.shellcheckrc` lists the three shellcheck rules the scripts break on purpose.

## Pinned versions

An install must get the same software next year as today, so nothing is taken from a moving
tag. `scripts/pins.py list` prints every pin; `scripts/pins.py check` (part of `make lint`)
fails when one is missing.

| What | Pinned how | Where | Who proposes an update |
|---|---|---|---|
| Service images (Memgraph, the graph server's base, Caddy, Authelia, CouchDB, Tailscale, Python for the socket proxy and the Google service) | `name:version@sha256:digest` | `stack/compose.yml` | Dependabot (`docker-compose`) |
| Base images of built images | `FROM name:version@sha256:digest` | each `Dockerfile` | Dependabot (`docker`) |
| The gateway base (OpenClaw) | the same, as an `ARG` default | `stack/gateway/Dockerfile` **and** the default in `stack/compose.yml` | by hand; the two must agree (`pins.py check`) |
| Python packages in images | exact versions with hashes, installed with `--require-hashes` | `<image>/requirements.in` → `requirements.txt` | Dependabot (`pip`), or `make lock` |
| Test and lint tools | the same | `requirements-dev.in` → `requirements-dev.txt` | Dependabot (`pip`) |
| Go modules of the Telegram tools | `go.sum`, built with `-mod=readonly` | `telegram-backup/tools/*/` | Dependabot (`gomod`) |
| rclone | version + sha256 of the archive, one per architecture, checked at build | `telegram-backup/Dockerfile` | by hand, from upstream's checksum file |
| tdl | its Go module's version in `go.mod`, checked by `go.sum`, built here | `telegram-backup/tools/tdl/` | Dependabot (`gomod`) |
| The LiveSync bridge | upstream commit + a patch whose result is checksummed | `stack/sync/bridge/` | by hand (`stack/sync/bridge/README.md`) |
| GitHub Actions | commit SHA with the version in a comment | `.github/workflows/` | Dependabot (`github-actions`) |
| Lint tool images | digest | `scripts/dev` | by hand |

Not pinned, and why:

- **Debian packages** installed in the images (`apt-get install chromium`, `git`, `curl`, …).
  Debian has no lock file; the pinned base image fixes the release, and a rebuild picks up
  that release's security updates, which is wanted. Chromium is the large one.
- **Deno packages of the bridge**: `deno install` resolves them at build time. The upstream
  commit and the checksum of the patched sources fix the code, not every package under it.

Moving a pin by hand: change the version, then the digest
(`docker buildx imagetools inspect name:version --format '{{.Manifest.Digest}}'` — use the
digest of the multi-architecture index, not of one platform), run `make lint test`, then
`make e2e`. `scripts/update-check.py` on a running installation reports what is behind
upstream and compares what runs with what the tree pins.

`THIRD_PARTY_LICENSES.md` records the version of every pin, so every bump changes it:
`python3 scripts/third-party-licenses.py` regenerates it (`--check` is the test). On a
Dependabot pull request, `.github/workflows/dependabot-licences.yml` does that by itself: it
commits the regenerated file to the branch and starts `test.yml` for that commit, planned like
the pull request. A new dependency still needs its licence added to the script's table by hand.

Dependabot groups the minor and patch updates of ordinary dependencies; majors come one pull
request each. Majors of `neo4j` (the Bolt client the code uses to reach Memgraph) and `mcp` are
ignored, and the images stay on Python 3.12 until onnxruntime (the meetings server's speech models)
ships wheels for 3.15; patches still come. Node is 24 for the gateway (`suslik/Dockerfile`) and in
the workflows.

`make lock` regenerates the hashed `requirements*.txt` files; it keeps the versions already
locked unless the `.in` file asks for something else (`DEV_LOCK_UPGRADE=1 make lock` takes
the newest of everything).

## Images: built locally, or pulled

`./install` builds the stack's own images on the machine (`IMAGE_SOURCE=build`, the
default). `IMAGE_SOURCE=pull` pulls them instead, from
`IMAGE_REGISTRY/IMAGE_NAMESPACE/<name>:IMAGE_TAG` (docs/INSTALL.md §3). `scripts/stack` is the
only place that turns these settings into image names; `scripts/stack image-name scheduler`
prints one.

`images.yml` builds, scans and — only when asked — publishes them. Publishing needs **both** a
release tag and the repository variable `PUBLISH_IMAGES` set to `true`; without the variable a
tag builds and scans everything and pushes nothing. Published images go to
`ghcr.io/<owner>/<repository>/<name>` with the release tag and `latest`, for amd64 and arm64,
with an SBOM and build provenance attached and attested.

The scan fails the job only for a critical vulnerability that has a fix and sits in a layer
this repository adds (`scripts/ci-scan-gate.py`). Findings in the pinned base image are listed
in the job summary; the fix for those is to move the pin.

Which images exist is read from `stack/compose.yml` (`scripts/pins.py images`): a service with
a `build:` section is built, scanned and published without a change to the workflow.

An upstream build (every green push to main) and an experimental build build only the images that
changed. `scripts/image_reuse.py` keys each image by a hash of what it is built from: every file of
its build context (its Dockerfile too), its build arguments with the pinned bases, the platforms,
and the recipe (`images.yml`, the scan and its gate). Each release that publishes images carries
`images.inputs` beside `images.lock`, one `<name> <hash> <built>` line per image. The next build
reuses the digest of the newest published release of its kind when the hash is the same, the digest
is less than a week old and the registry still serves it, and builds, scans and pushes the rest in
parallel. A release by hand reuses nothing and builds every image from scratch. In the same way an
upstream build reuses the Telegram tools and the setup page's gate (`gate.wasm`,
`connect-src.txt`) that an earlier build made from the same `telegram-backup/tools` and
`setup/gate` trees (the Actions cache). The tarball, `setup.sh` and the page are built for every
release, since they name it.

## A release

1. `make ci && make e2e-full` on the commit.
2. `gh workflow run release-draft.yml -f version=X.Y.Z -f prerelease=false` builds every asset
   once (the gate and the setup page, `suslik-X.Y.Z.tar.gz`, `setup.sh`, `SHA256SUMS`) into a
   draft release `vX.Y.Z`. With `prerelease=true` it publishes a pre-release instead (the setup
   pre-releases are `v0.9.0-setup.N`). A release candidate `X.Y.Z-rcN` runs with
   `prerelease=false`, so its images are pushed by digest and pinned in `images.lock` like a
   full release's (still private packages); publish its draft with
   `gh release edit vX.Y.Z-rcN --draft=false --prerelease`. Its images never get the
   `vX.Y.Z`/`latest` names.
3. Publishing the draft (`gh release edit vX.Y.Z --draft=false`) uploads nothing, so the bytes
   reviewed are the bytes published. The tag starts `release.yml`, which writes the release notes
   from the commit subjects since the previous tag, grouped by type, so write subjects as
   `type(scope): what changed` (`feat`, `fix`, `perf`, `docs`, `refactor`, `test`, `ci`, `chore`).
   `python3 scripts/changelog.py vX.Y.Z` prints the same text beforehand. The tag also starts
   `images.yml` and the full install test.

## The public tree

This repository is where development happens: branches, pull requests and CI, with nothing
exported from anywhere else. An installation keeps its own files (settings, rule files, its
diaries and host scripts) in the same working tree, untracked and ignored, so a checkout
of an installation tracks exactly this history.

`scripts/publish-export.sh` (`make export DEST=/new/dir`) still builds the tree as a fresh
repository, the tracked files minus `config/publish-exclude.txt`, and scans it for secrets
with gitleaks; `make test-clean` and `make reuse` run on that tree, and
`tests/test_publish_export.py` checks it. In a checkout of this repository the export of a tree
is the tree itself.
