# Working on the code

Everything CI checks can be run on your own machine with the same commands. You need
`docker`, `git`, `make` and `python3` (3.11 or newer).

## The checks

```
python3 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements-dev.txt

make lint          # pins, ruff, shellcheck, actionlint
make test          # unit tests (pytest; node --test when node is installed)
make compose       # docker compose config for every combination of module profiles
make ci            # the three above: what a pull request must pass

make guard         # only the guard tests: public-tree export with gitleaks, pins, licences
make test-clean    # the unit tests on the committed tree in clean python 3.11 and 3.12 containers
make go            # the Go tools: modules verify, offline build is reproducible
make setup-page    # the setup page: re-check the gate's proofs, build gate.wasm, test and build the page (needs lake, node)
make e2e           # the from-scratch install test, quick profile (about 15 minutes)
make e2e-full      # ... with the media, sync and Google modules and domain mode
```

`make` only forwards to `scripts/dev`; `scripts/dev` with no argument lists the commands.
shellcheck and actionlint run from pinned images when they are not installed, so nothing but
the Python packages above is installed on your machine.

A pull request has one check to wait for: **CI verdict** (`test.yml`), which passes when every
job that ran passed. `scripts/ci-changes.py` decides which jobs a pull request needs from the
files it changes and lists them in the run's summary; a docs-only change runs the guards, lint
and the unit tests once. `PYTEST_SHARD=2/3 make test` runs one shard on your machine.

| Workflow | Runs | When |
|---|---|---|
| `test.yml` | `make lint`, `make guard` (the public-tree export and its gitleaks scan, pins, licences), gitleaks on the new commits | every push and pull request |
| | `make test` in three shards, on Python 3.12, and 3.11 too when code changed, with a scratch Memgraph | every push and pull request |
| | `make compose`, `make go`, the `suslik.yml` suites, `make setup-page` (`setup.yml`), the `install.yml` quick install, an amd64 build and Trivy scan of each changed image | pull requests that touch them (`scripts/ci-changes.py`); every push to `main` |
| | `scripts/pins.py verify` (did a pinned tag move upstream?) | Mondays |
| `install.yml` | `make e2e` | from `test.yml` (above) |
| | `make e2e-full` | nightly, and on a release tag |
| `images.yml` | every image the stack builds, for amd64 and arm64, with a Trivy scan | pushes to `main` that touch an image, nightly, release tags |
| `release.yml` | the GitHub release with a changelog | a tag `vX.Y.Z` |

### Tests

`pytest` runs against an invented installation (`tests/fixtures/instance.env`, "Alex
Example") and never reads `config/instance.env`. Tests marked `live` need the author's own
graph and are deselected by `pytest.ini`. A few tests skip themselves when what they compare
with is not there (a real `config/instance.env`, a scratch Memgraph named by
`PEOPLE_GRAPH_TEST_BOLT`); `make test-clean` and CI provide the Memgraph.

Write paths relative to the checkout and container names through `COMPOSE_PROJECT_NAME`; an
installation's own values belong in `config/instance.env`, not in tracked code.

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
| rclone, tdl | version + sha256 of the archive, one per architecture, checked at build | `telegram-backup/Dockerfile`, `telegram-backup/tools/build.sh` | by hand, from upstream's checksum file |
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

## A release

1. `make ci && make e2e-full` on the commit.
2. `git tag vX.Y.Z && git push origin vX.Y.Z`.
3. `release.yml` writes the release notes from the commit subjects since the previous tag,
   grouped by type, so write subjects as `type(scope): what changed`
   (`feat`, `fix`, `perf`, `docs`, `refactor`, `test`, `ci`, `chore`).
   `python3 scripts/changelog.py vX.Y.Z` prints the same text beforehand.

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
