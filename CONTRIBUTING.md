# Contributing

Thank you for looking. This is one person's system made installable, pre-release, and it
holds very private data for whoever runs it; changes are judged first on whether they keep
that safe.

> **Before you write code:** the project is dual-licensed — the public code under the GNU
> AGPL version 3 only ([LICENSE](LICENSE)), and commercial licences sold by the copyright
> holder ([COMMERCIAL.md](COMMERCIAL.md)). A contribution can be merged only after you have
> signed the contributor licence agreement, [CLA.md](CLA.md). Please read it first: you keep
> your copyright, grant a licence that allows both kinds of licence, and the project promises
> your contribution stays available under the AGPL.

## The contributor licence agreement

- **Every author of every commit** in a pull request signs [CLA.md](CLA.md) once, before the
  pull request can be merged. If you contribute for an employer, they must agree too (CLA.md §5).
- **How:** a check on the pull request (a CLA assistant) lists the authors who have not signed
  and asks each to comment `I have read the CLA Document and I hereby sign the CLA`. The
  check records the signature and turns green. It is switched on when the public repository
  is created; until then, open an issue instead of a pull request.
- **A `Signed-off-by` line is not enough.** The Developer Certificate of Origin says you may
  submit the code; it does not allow the code to be licensed under other terms, which a
  dual-licensed project needs. Sign-offs are welcome in addition.
- Do not submit code you did not write (copied from another project, generated from a
  source you cannot name, or owned by your employer without their consent). Third-party code
  goes in a separate pull request that says where it comes from and under which licence
  (CLA.md §7); code under the GPL, AGPL or no licence at all cannot be accepted.
- New files need no copyright header: [REUSE.toml](REUSE.toml) declares copyright and
  licence for the whole tree, and no file names its author. A new source file (Python, shell,
  Go, JavaScript, a Dockerfile) carries one comment line with the SPDX licence identifier
  `AGPL-3.0-only`, as its neighbours do: `scripts/spdx.py add` writes it, the tests check it,
  and `make reuse` runs the REUSE linter on the exported tree.
- A new dependency needs its licence looked up: `make licenses` fails until the table in
  `scripts/third-party-licenses.py` has a row for it, and regenerates
  [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md). GPL, AGPL and unlicensed code cannot be
  linked into this project's code (a commercial licence could not cover it).

## Set up

```
git clone <this repository> && cd <the checkout>
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements-dev.txt     # pytest, PyYAML, the Bolt driver, ruff
```

Python 3.9+ for the scripts, 3.12 in the containers. The scripts, the installer, the
scheduler and the skills use the standard library only; keep it that way unless there is a
strong reason.

You do not need a running installation to work on most of the code. To run one, follow
[docs/INSTALL.md](docs/INSTALL.md) on a machine or VM you do not mind rebuilding.

## Tests

```
.venv/bin/python -m pytest -q                      # everything; about a minute, no network, no Docker
.venv/bin/python -m pytest -q tests/test_stack.py  # one area
scripts/e2e-install-test.sh                        # a from-scratch install in a nested Docker; ~15 min, needs privileged containers
E2E_FULL=1 scripts/e2e-install-test.sh             # the same plus the media, sync, Google and domain-mode modules
make ci                                            # what a pull request must pass: lint, tests, compose validation
```

CI runs these same commands; [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) lists them, and explains
how versions are pinned and how to move a pin.

Before you push, `scripts/ci-local` runs the checks and tests your change can affect, in seconds
to about two minutes and without Docker; run `scripts/ci-local --install-hook` once and the
pre-push hook runs it for you. It is the first of three tiers (docs/DEVELOPMENT.md, "Three
tiers"): the fast CI on every push, the full CI before a merge.

- The suite is hermetic: it runs against an invented person (`tests/fixtures/instance.env`,
  `tests/fixtures/rules/`) and never reads your `config/instance.env`.
- Tests marked `live` need a real graph and are deselected by default (`pytest.ini`).
- A new check must be able to fail. Break the code it covers once and watch the test go red
  before you trust it.
- Touching `stack/compose.yml`, the socket proxy, the installer or `selfadmin/`: run
  `tests/test_stack.py`, `tests/test_dockerproxy.py`, `tests/test_installer.py`,
  `tests/test_selfadmin.py`, and the install test if you can.

## The guards

Nobody's personal data belongs in the repository, and no list of words or names guards that:
it is on you and on review. Two checks run on every change, and they will fail on your machine
if your change trips them:

| Check | Fails when |
|---|---|
| gitleaks (`make guard`, the export's scan, and CI on the new commits) | it finds a secret (`.gitleaks.toml` allows only the tests' invented keys, by file and value). Needs no installation; `make guard` fetches the pinned gitleaks |
| `tests/test_language_pack.py` | a file contains Cyrillic text and is not classified in [docs/LANGUAGE_PACK.md](docs/LANGUAGE_PACK.md) |

So: **examples, comments, prompts and fixtures use invented people**
(`Alex Example`, `*.example` addresses, phone numbers from ranges reserved for fiction), and
anything that depends on one person's language or habits goes into `config/rules/` with a
neutral `*.example.json`.

Never commit `config/instance.env`, `secrets.env`, `.env`, anything under `state/`, or real
exports. Do not paste logs with message text into issues.

## What the apps show

The apps show the server's answers as they are, so these rules hold for every text and field
they draw:

- **One source of truth.** A fact the apps show in two places comes from one field. A source's
  memory state (on or off, how much is in memory, current or behind, when it runs) is `state` on
  `GET /api/v1/memory/sources` (`src/sources.js` `stateOf`), and nothing else computes it.
- **Status runs to its end.** A "do it now" action reports queued, then running since a time,
  then done with a result (a count, or "nothing new") or failed with a plain reason. Never
  "done" when it has only started.
- **Plain words.** No internal names in text: namespace, episode, the graph, job, container,
  file names, HTTP codes, raw errors. Raw detail goes to the log; the app gets a sentence.
- **Times as timestamps.** Never format a date or a clock time into text: the server's zone
  is not the reader's. Send epoch seconds and let the apps format them locally.

`suslik/test/sources.test.js` fails on a dated or jargon `why` or `behind` sentence, or a
`state` that disagrees with the switch or the count.

## Every app has every feature

A new user-facing feature lands on all three apps (Android, Mac, iPhone) in the same set of
pull requests, or `suslik/features.yml` says, for each app that lacks it, either that it is
app-specific on purpose (`platform_specific`, with the reason) or that it is a gap: `missing`
or `partial` with `<app>_deferred:` naming an open issue in that app's repository. Every app's
README lists its gaps by id, so the count goes down only by landing them. A new gateway route
goes into the feature's `gateway:` (or `gateway_internal:`, saying why no app shows it); CI fails
on a route nobody named. Rules: [suslik/docs/FEATURES.md](suslik/docs/FEATURES.md).

## Commits and pull requests

Commit subjects: `type(scope): lowercase imperative phrase`

- types: `feat`, `fix`, `perf`, `test`, `ci`, `docs`, `refactor`, `chore`;
- scope: the component as the tree names it (`installer`, `stack`, `graph-tools`, `selfadmin`, ...);
- name the main change only; no trailing period; under about 72 characters;
- examples: `fix(scheduler): hold a job lock only while the job runs`,
  `docs(install): describe the answers file`.

Keep commits small and each one passing. In the pull request say what changed, why, how you
tested it, and what you did not test. A change to a security default (anything in
[docs/SECURITY.md](docs/SECURITY.md)'s tables) needs the reason and a test.

## Where things are

[docs/PACKAGING.md](docs/PACKAGING.md) explains the settings layer, the modules, the compose
project and the installer. Module pages are in `docs/modules/`; each says honestly what has
been proven on a new install — keep that statement true when you change a module.
Adding a password manager to logins: [docs/LOGIN_PROVIDERS.md](docs/LOGIN_PROVIDERS.md).

## Reporting security problems

Not in a public issue: [SECURITY.md](SECURITY.md).
