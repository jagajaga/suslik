# Suslik server (suslik/)

The gateway (`suslik-gateway`) and meetings service of the Suslik apps, part of this repository; every path
below is relative to this folder.

Server for the Suslik apps (Android, macOS and iPhone): a private messenger between one person (the owner) and
their AI assistant running on OpenClaw. It handles owner sign-in
(password + TOTP, passkeys, or an existing Authelia account), keeps chats as OpenClaw sessions, streams
replies live, and adds files, search, notes, meetings, graphs, push and app self-update around them.
API: [docs/API.md](docs/API.md). Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

**Status:** a personal project in daily use by its author. It is published as is; expect it to follow one
deployment's needs, and expect breaking changes.

## Run it locally

Needs Node 24. No OpenClaw is needed for the tests. (The meetings service's tests: [meetings/README.md](meetings/README.md).)

```
npm ci && npm test
```

To start the server on your machine (data and generated keys go into `./data` and `./keys`, both ignored by git):

```
SUSLIK_SECRET_KEY_FILE=keys/secret.key SUSLIK_PUBLIC_ORIGIN=http://localhost:8000 SUSLIK_BASE_PATH= npm start
node src/cli.js set-password     # in another terminal: local owner password
node src/cli.js enroll-totp      # authenticator code for the owner (QR in the terminal)
```

`/healthz` reports whether OpenClaw is reachable and paired. Without OpenClaw the server starts and signs in,
but chats get no replies.

## Point it at your own OpenClaw

Everything comes from the environment (`src/config.js` documents every variable). The main ones:

| Variable | What |
|---|---|
| `OPENCLAW_URL`, `OPENCLAW_AGENT_ID` | your OpenClaw gateway's WebSocket and agent (pair the device the log names) |
| `SUSLIK_PUBLIC_ORIGIN`, `SUSLIK_BASE_PATH` | the public address the apps use, and the path prefix your proxy strips |
| `SUSLIK_OWNER_NAME`, `SUSLIK_BOT_NAME` | names shown in the apps and used in prompts |
| `AUTHELIA_URL`, `AUTHELIA_HOST`, `AUTHELIA_ALLOWED_USERS` | optional sign-in through an existing Authelia (nobody is allowed unless listed) |
| `SUSLIK_APP_CERT_SHA256`, `SUSLIK_APP_PACKAGE` | your Android build's signing certificate and package, for passkeys |

Secrets are never set in compose files: each is read from a file (`*_FILE`) and generated there on first start
when it is a key the gateway owns.

## Deploy with docker

One compose project (`deploy/docker-compose.yml`) runs the Suslik server: the gateway (`suslik-gateway`, next to an
OpenClaw stack behind a Caddy reverse proxy, `deploy/Caddyfile.snippet`) and its meetings service (`suslik-meetings`,
see below). Copy `deploy/.env.example` to `deploy/.env` (untracked) and fill in your host paths, origin and ids; the
meetings secrets go in their own file (template `deploy/meetings.env.example`, chmod 600) that
`SUSLIK_MEETINGS_ENV_FILE` names. Then:

```
deploy/deploy.sh            # build + restart both, wait until both are healthy (docker only, no root; DOCKER_HOST=ssh://... works)
```

`deploy.sh` refuses to run while a required setting is missing or a meetings host folder does not exist, and while a
live call is going on (`suslik-admin live status`; `--wait[=MIN]` waits for it to end, `--force` deploys anyway).
`SUSLIK_DEPLOY_ENV=/path/to/file` uses a settings file kept elsewhere. Public speaker models missing from
`$SUSLIK_MEETINGS_HOME/models` are fetched from their upstream URLs (`deploy/meetings-models.sha256`).

## Meetings service

`meetings/` is Suslik's meetings service: the server the apps upload recordings to (transcription with speaker
separation, summaries, notes into the vault), which the gateway proxies at `/api/v1/meetings/*`. It is Python, with
its own tests and image; see [meetings/README.md](meetings/README.md).

## Features on every app

Every app (Android, Mac, iPhone) has every feature. [`features.yml`](features.yml) names the only exceptions:
features that belong to some apps on purpose (`platform_specific`, with the reason) and gaps being worked on, each with
an open issue in the app's repository. CI maps every gateway route to a feature, and each app's CI checks its screens,
its gateway calls and its tests against the registry. Rules and workflow: [docs/FEATURES.md](docs/FEATURES.md); gaps:
`scripts/parity-report`.

## Repository hygiene

The repository's guards cover this folder like the rest of the tree: the secret scan (gitleaks, `../.gitleaks.toml`),
the licence checks, and `../scripts/check_workflows.py`, which keeps forks' pull requests off self-hosted runners. CI runs this
folder's own tests in the `suslik` workflow (`../.github/workflows/suslik.yml`).

## Licence

GNU Affero General Public License version 3 only (AGPL-3.0-only); see [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
