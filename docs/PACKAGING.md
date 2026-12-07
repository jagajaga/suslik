# Design: settings, modules, the stack, the installer

How one person's hand-built system became something `./install` can set up for somebody else,
and the decisions that follow from it. Read [INSTALL.md](INSTALL.md) to use it and
[SECURITY.md](SECURITY.md) for what it defends; this page is for changing it.

## 1. Three kinds of configuration, three places

| Kind | File | In git | Read by |
|---|---|---|---|
| **Instance settings** — who the owner is and where things live | `config/instance.env` | no (example: `config/instance.example.env`) | everything |
| **Rules** — word lists that depend on the owner's language and habits | `config/rules/<name>.json` | no (neutral default: `<name>.example.json`) | Python |
| **Secrets** — tokens, passwords, keys | `secrets.env`, `.env` (two bootstrap passwords), rclone config, `hmac.secret` | no (template: `secrets.template.env`) | the host applier and compose only |

The test for "setting or secret": if leaking it lets someone act as the owner or read their
data, it is a secret. A bucket *name* is a setting; its access key is a secret. Settings may be
mounted into any container; secrets go only to the services that need them (§7).

Code carries neutral defaults only. A value that must exist (the vault path, the owner's
Telegram id) has no default: the consumer stops with a message naming the key.

## 2. The settings file

`config/instance.env` is a plain `KEY=value` file, because that is the one format that Python,
bash and docker compose (`env_file`) all read without a converter.

```
# comment
KEY=value
KEY="value with spaces"
LIST="first,second,third"
PAIRS="label=value,label=value"
```

No interpolation, no escapes, no trailing comments; a value may not contain `"`, `$`, a
backslash or a backtick. The loaders reject anything else, so the readers cannot disagree.

**Loaders** (the only code that parses the file):

- Python — `config/instance_settings.py`: `get(key, default="")`, `get_list(key)`,
  `get_map(key)`, `rules(name)`.
- bash — `. config/instance_settings.sh` exports every key; `instance_list KEY` splits a list.
- POSIX sh inside the gateway — `python3 "$MYBOT_CONFIG_DIR/instance_settings.py" get KEY`.

**Lookup order:** process environment, then the file, then the caller's default. So a one-off
override is `KEY=x ./script`, and tests point `MYBOT_INSTANCE_ENV` at a fixture.

**How each runtime gets it:**

| Runtime | Mechanism |
|---|---|
| Host scripts | locate `config/` relative to their own file, then load |
| Containers running repo Python | compose mounts `./config` at `/opt/mybot/config` (read-only) and sets `MYBOT_CONFIG_DIR` |
| Compose `${VARS}` | `scripts/stack` passes `config/instance.env` and `.env` to `docker compose` as environment files, with one profile per module |

Naming rule: a key in `instance.env` never reuses a name that means something else inside a
container. The host vault path is `VAULT_HOST_DIR` because `VAULT_DIR` is the in-container
path (`/vault`).

## 3. Identity schema

All keys are documented in `config/instance.example.env`. The identity block:

| Key | Meaning |
|---|---|
| `OWNER_NAME`, `OWNER_FIRST_NAME` | the name that signs the owner's own messages in the vault |
| `OWNER_GRAPH_FORMS` | graph entity names that are the owner |
| `OWNER_NICKNAMES` | forms others use to address the owner (never someone else's nickname) |
| `OWNER_EMAIL_NAMES` | `From:` display names that mean "me" |
| `OWNER_ALIASES` | aliases on the owner's people-registry record |
| `OWNER_MENTION_WORDS` | words in meeting notes that refer to the owner |
| `OWNER_EMAILS`, `OWNER_EMAIL_LOCALPART_HINTS`, `OWNER_IDENTIFIERS` | addresses and handles that are "me" |
| `TELEGRAM_OWNER_ID`, `TELEGRAM_EXPORT_SELF_ID` | the account the bot answers; the account id inside old exports |
| `GMAIL_ACCOUNTS`, `GOOGLE_PRIMARY_ACCOUNT` | `label=address` in sync order; the label upper-cased is the secret suffix |
| `OWNER_TZ`, `BOT_NAME` | fallback time zone; the assistant's name in host notifications |
| `OWNER_LANGUAGES` | the languages the owner writes in (ISO 639-1, default `en`): whose locale data reads dates |

The five name lists stay separate on purpose: they are different sets in practice (a mishearing that
is safe to filter out of nickname suggestions would wrongly hide a real contact if it were a
graph form). The installer asks for the name once and derives all five; an owner can
then tune them.

## 4. Modules

| Module | Needs | Settings it reads |
|---|---|---|
| **core: assistant** (gateway, skills) | LLM key; a bot token only for Telegram | `TELEGRAM_OWNER_ID`, `DOMAIN`, `COMPOSE_PROJECT_NAME` |
| **core: graph** (Memgraph, graphiti, graph-tools, the embedder, people panel) | an extraction key (Anthropic or OpenAI) or a Claude subscription; about 3.8 GB of memory for the embedder | `OWNER_*`, `GRAPH_LLM_*`, `GRAPH_MCP_LLM_*` |
| **core: vault** (capture, vault-fs, snapshots) | — | `VAULT_HOST_DIR` |
| Telegram history (`telegram-backup/`) | Telegram session | `TELEGRAM_BACKUP_DIR`, `TELEGRAM_EXPORT_SELF_ID`, `MEDIA_*` |
| Gmail | Google OAuth per account; an LLM key for sender verdicts (`GMAIL_LLM_*`) | `GMAIL_ACCOUNTS`, `OWNER_EMAIL*` |
| Calendar / Contacts | Google OAuth | `GOOGLE_PRIMARY_ACCOUNT` |
| WhatsApp | backup key, Google token | `WHATSAPP_DATA_DIR`, `WHATSAPP_BACKUP_EMAIL`, `WHATSAPP_NUMBERS` |
| Google Timeline | a Takeout in `DATA_DIR/maps-takeout` | `DATA_DIR` |
| Meetings | the meetings server (service `meeting-sync`, built from `suslik/meetings/server`) | `MEETING_SYNC_DATA`, `MEETING_SYNC_URL`, `MEETINGS_SERVER_DIR`, `SUSLIK_MEETINGS_URL` |
| Proactive (brief, promises, nudges) | — | `PROACTIVE_MODEL`, `ANTHROPIC_BASE_URL`, `OWNER_TZ` |
| Media (encrypted attachments) | rclone crypt remote, HMAC secret | `MEDIA_S3_ENV`, `MEDIA_REMOTE` |
| Backups, health, updates | restic password, rclone remotes | `BACKUP_*`, `HEALTH_EXTERNAL_CONTAINERS` |
| Self-administration | an authenticator app (approval codes) | `SELFADMIN`, `SELFADMIN_APPROVAL`, `SELFADMIN_NOTIFY`, `SELFADMIN_UPDATES`, `SELFADMIN_CODE`, `SECRETS_PANEL_URL` |
| Logins and guarded payments | a password manager (Proton Pass, Bitwarden / Vaultwarden: [LOGIN_PROVIDERS.md](LOGIN_PROVIDERS.md)), self-administration | `LOGINS`, `LOGINS_PROVIDER`, `LOGINS_VAULT`, `LOGINS_BW_*`, `LOGINS_PASS_CLI` |

A service that already runs moves in two releases: see [A service that already runs](modules/connectors.md#a-service-that-already-runs-two-releases).

A module is on when its name is in `MODULES` (`config/instance.env`). A module that is off has
no container, no job, no health check and no required setting. §7 maps modules to services.

**Modules and extensions.** After the migrations, `MODULES` keeps only the platform's modules (`auth`, `sync`, `media`, `people`, `proactive`,
`backup`, `selfadmin`, `suslik`, `logins`); in step 1 nothing has moved yet. A service that is its own extension (one `connector.json` under
`connectors/catalog/<id>/`, [modules/connectors.md](modules/connectors.md)) is switched on and off in the registry
instead: from the apps, or by the registry's on-marker `MYBOT_STATE_DIR/connectors/<id>/on`. While such an extension
still has a `legacy.module`, its first on-state is read from `MODULES` once, and every later switch is written to both
places, so going back to older code finds `MODULES` as it was left. When an installation is on the standard layout the
`legacy` block goes, and the extension is switched in the registry alone. An extension that is off has no container,
no job and no required setting, like a module that is off.

**Owner-installed modules.** A module the owner installs for himself (LinkedIn is the example) is neither a module of
this table nor an extension of the catalog: it lives in `DATA_DIR/modules/<id>/` with a `module.json`
(`connectors/module.schema.json`), is switched on by `OWNER_MODULES`, and gets its compose services, its
connectors-proxy route and its scheduler jobs from `scripts/owner_modules.py`. The project never builds, ships or
publishes it: no image of one is in the build matrix, a release or `images.lock`.
[modules/owner-modules.md](modules/owner-modules.md) has the definition and the rules.

## 5. The guards: nothing of one installation in the code

An installation's own values (names, ids, addresses, domain, paths, account labels) live in
`config/instance.env` and `config/rules/`, never in tracked code: write paths relative to the
checkout and container names through `COMPOSE_PROJECT_NAME`, and use invented people in
examples, comments, prompts and fixtures. The checks on the tree are pattern-based, not lists
of words: gitleaks looks for secrets (`.gitleaks.toml`), and the language check below.

**Language** — word lists and patterns in Russian are a language pack, not somebody's habits;
`tests/test_language_pack.py` fails when a file with Cyrillic text is not classified in
[LANGUAGE_PACK.md](LANGUAGE_PACK.md).

The tests run against a synthetic persona (`tests/fixtures/`). Tests that need a real graph
are marked `live`, deselected by default (`pytest.ini`), and read what they expect from
`EVAL_*` environment variables.

## 6. An installation is an instance

Everything that differs between two installations is in three untracked places:
`config/instance.env`, `config/rules/*.json` and the secrets files. The checkout itself is the
same for everyone, so `git pull && ./install` is the update. Back those three up with the
vault ([modules/backup.md](modules/backup.md)).

## 7. The stack: one compose project, hardened by default

`stack/compose.yml` is the whole system. It is started through `scripts/stack`, which passes
the settings files and one profile per module in `MODULES`; `scripts/stack-init.py` writes the
generated config first ([INSTALL.md](INSTALL.md)).

| Module (`MODULES`) | Services | Jobs (`config/jobs.toml`) |
|---|---|---|
| core (always) | `openclaw-gateway`, `memgraph`, `graphiti-mcp`, `graphiti-proxy`, `graph-tools`, `graph-tools-proxy`, `scheduler`, `docker-proxy` | health-monitor, health-summary, update-check, vault-snapshot, openclaw-watch, link-people |
| `auth` | `edge` (Caddy), `secrets-panel`, `graph-ui`; `authelia` when `AUTH_MODE=domain` | secrets-apply |
| `sync` | `couchdb`, `bridge` (`stack/sync/bridge/`) | — (the bridge reconciles itself) |
| `media` | `media-proxy` | — |
| `meetings` | `meeting-sync` (Suslik's meetings server, built from `suslik/meetings/server`, or `MEETINGS_SERVER_DIR`; left out with `MEETINGS_SERVER=external`, when it runs outside the stack) | meetings-incremental, proactive-digest |
| `tailnet` | `ts-openclaw` | — |
| `telegram` | run-on-demand `telegram-backup`, `graphiti-feeder` | telegram-backup, telegram-incremental |
| `whatsapp` | run-on-demand `whatsapp-importer`, `media-upload` | whatsapp-import |
| `gmail` | `google-actions`; run-on-demand `gmail-feeder` | gmail-incremental |
| `calendar` | `google-actions` | calendar-export, google-contacts, google-token-check |
| `people` | — | people-digest, people-notes |
| `proactive` | — | proactive-brief, proactive-nudges, proactive-promises |
| `backup` | run-on-demand `backup` (restic, rclone), `memgraph-restore` | bot-backup, backup-recover |
| `selfadmin` | `selfadmin` (the assistant's requests to change its installation; [SELF_ADMIN.md](SELF_ADMIN.md)) | — (the service polls) |

Two ways in, chosen by `AUTH_MODE`:

- `local` (default): plain HTTP on `127.0.0.1:8080`, one user, password checked by Caddy.
  No DNS, no certificate. Reach it over an SSH tunnel or `tailscale serve`.
- `domain`: `https://DOMAIN` with the Authelia portal (password + second factor);
  `EDGE_TLS` picks Let's Encrypt, Caddy's own CA, or plain HTTP behind another proxy.

**Hardening defaults** (each is asserted by `tests/test_stack.py`):

| Default | How |
|---|---|
| Only the auth proxy is published, on loopback | `edge` is the only service with `ports`, bound to `EDGE_BIND` (127.0.0.1). `AUTH_MODE=domain` with public certificates needs `EDGE_BIND=0.0.0.0` and ports 80/443, set on purpose |
| The gateway trusts one address | network `gateway` holds the proxy (pinned at `STACK_NET.2`) and the gateway only; `gateway.trustedProxies` is that one address. Both templates strip `Remote-*` headers from clients |
| No flat network | `mcp` (gateway ↔ MCP proxies and the Google service), `graph` (Memgraph and its clients), `edge` (proxy ↔ portal, panels, CouchDB), `sync` (CouchDB ↔ bridge), `control` (scheduler ↔ socket proxy) are `internal`. Services that call APIs join `egress`, where containers cannot reach each other (`enable_icc=false`) |
| Each service sees only its secrets | `stack-init.py` writes `STATE_DIR/secrets/<scope>.env` from `secrets.env` + `.env` (`SCOPES` in that file). The gateway gets the model key, bot token and transcription keys; no Google credentials, no graph or CouchDB password |
| Google credentials stay off the assistant | the scheduler's jobs (calendar, contacts, Gmail) and the `google-actions` service read them. The `google-actions` and `gmail` skills call that service (`GOOGLE_SIDECAR_URL`) when their own environment has no credentials: events and drafts (guests refused unless `GOOGLE_ACTIONS_INVITES=on`), sending an existing draft (refused unless `GOOGLE_ACTIONS_SEND=on`), and single API calls for the `gmail` skill through that skill's own gate — exact hosts, no send, no permanent delete; `GOOGLE_MAIL_TOOL=off` removes them (`openclaw/skills/google-actions/sidecar.py`) |
| The Docker socket is behind a filter | only `docker-proxy` mounts it; the scheduler talks to the proxy (`DOCKER_HOST`) and can create and control only this project's unprivileged containers with mounts under the checkout, the vault and the data directory (`stack/dockerproxy/proxy.py`) |
| Shell commands need approval | `EXEC_MODE=ask` → `tools.exec.mode` |
| The browser cannot open private addresses | `BROWSER_PRIVATE_NETWORK=off` → `browser.ssrfPolicy` |
| `no-new-privileges` everywhere, capabilities dropped where possible | every service has `no-new-privileges`. `cap_drop: ALL` on the auth proxy, the MCP proxies, the panels, graph-tools, media-proxy, the portal, the scheduler and Memgraph; the gateway drops `NET_RAW`/`NET_ADMIN`. Stock images that switch user at start (CouchDB, graphiti, the bridge, Tailscale) keep Docker's default set |
| Non-root where the image allows | scheduler, secrets-panel, media-proxy, authelia, Memgraph run as `PUID:PGID`; graph-tools, graph-ui as their image user |

**The scheduler is the exception, on purpose.** It runs the repo's scripts the way a host
user would: it reads `secrets.env` and has the checkout, the assistant's home
(`OPENCLAW_CONFIG_DIR`; `openclaw/` of the checkout unless set), the vault and the data directory
mounted read-write. It publishes nothing and shares a network with no service but the socket
proxy. It is not root-equivalent on the host: Docker calls go through `docker-proxy`
([SECURITY.md](SECURITY.md) lists what that proxy allows and its limits). A consequence: every path a
job mounts into a container must sit under `PROJECT_ROOT`, `OPENCLAW_CONFIG_DIR`, `VAULT_HOST_DIR` or `DATA_DIR`,
and a job cannot start another compose project.

**`openclaw.json`** is rendered once by `scripts/render-openclaw.py` from
`openclaw/openclaw.template.json` and the settings (`TELEGRAM_OWNER_ID`, `BOT_MODEL`,
`EXEC_MODE`, `BROWSER_PRIVATE_NETWORK`, `GATEWAY_TRUSTED_PROXIES`, `CONTROL_UI_PATH`,
`CONTROL_UI_ORIGINS`, `BOT_SKILLS`, `BOT_SKILLS_OFF`, `MODULES`). The gateway rewrites the file
afterwards (`meta`, `wizard`), so it is rendered only when absent;
`render-openclaw.py --compare FILE` lists the key paths that differ, never values, and
`--update FILE` copies only the settings-derived keys into an existing file (used after a
change of `AUTH_MODE`, `STACK_NET`, the model or the modules). The plugins installed in the
`extensions` directory next to the file (each with an `openclaw.plugin.json`, such as `suslik-cards`) are
allowed and enabled; `--update` never removes a plugin from `plugins.allow`, leaves `tools.deny` alone and
keeps the keys of an MCP server's entry that the render does not set. Further settings:
`TELEGRAM_API_ROOT` (a self-hosted Bot API), `BOT_LLM_BASE_URL` with `BOT_MODEL=<provider>/<id>`
(any OpenAI-compatible endpoint; key `BOT_LLM_API_KEY`), `BOT_FALLBACK_MODELS` (the model's
`fallbacks`: OpenClaw moves to them when the primary fails, a 403 or 404 included) and
`BOT_UTILITY_MODEL` (titles and short tasks).

**Which model setup picks.** With an Anthropic or OpenAI API key, `scripts/setup_boot.py` asks
the provider which models the key sees (`GET /v1/models`) and sends a one-token request to the
candidates of `config/models.json`, best first (a project can list a model it may not call), and
writes the first that answers as `BOT_MODEL`, the next as `BOT_FALLBACK_MODELS` and the first
title candidate that answers as `BOT_UTILITY_MODEL` and the Suslik server's naming model. The
ids there are exact: OpenClaw rewrites some ids to others (`openai/gpt-5.6` becomes
`openai/gpt-5.6-sol`), which a key may not be allowed. A key that may use none of them fails the
assistant step. `config/models.local.json` (same shape, only what differs) changes an order on
one machine; a `BOT_MODEL` in the answers skips the choice.

**The gateway image** is built (`stack/gateway/Dockerfile`): upstream at a pinned version
plus Debian's Chromium at the path the config names, and the tailscale CLI. No manual
provisioning step; `GATEWAY_BROWSER=0` leaves the browser out.

## 8. Jobs: one manifest

`config/jobs.toml` defines every periodic job once: schedule (cron lines or an interval, in
`OWNER_TZ`), commands, time limit, start jitter, catch-up after downtime, failure handling.

The `scheduler` container (`stack/scheduler/scheduler.py`) runs them. It is a small Python
loop rather than supercronic, because the same parser then serves the scheduler and the
tests, there is no third-party binary to pin, and each job leaves a state file the health
monitor reads. Per job: one instance at a time (a lock; an overlapping tick is skipped), a
log in `<state>/scheduler/logs/<job>.log` (rotated at 5 MB), the whole process group killed
at the time limit, a catch-up run at start when a scheduled time passed while it was down. A
failed job shows up as `unit:<job>` in the health monitor ([HEALTH.md](HEALTH.md)), which
alerts with its usual dedupe and quiet hours; jobs marked `on_failure = "notify"` (the
monitor itself, the exports) also message the owner directly. `scheduler:down` is critical.

Jobs whose tools are not in the scheduler image start one of the stack's run-on-demand
services (profile `jobs`) through the socket proxy, each with only the mounts and the secrets
file it needs:

- `bot-backup` runs `scripts/backup.py` in the scheduler; restic and rclone run in `backup`
  (those directories read-only, `DATA_DIR/backups` read-write, no Docker), and the restore
  test boots the snapshot in `memgraph-restore` (no network). The graph's snapshot itself is
  taken online in the running Memgraph. A run killed mid-way is recorded as failed by
  `backup-recover` ([modules/backup.md](modules/backup.md)).
- `telegram-backup` runs through `scripts/telegram-backup.sh`, which starts the
  `telegram-backup` service (the image with tdl, 7-Zip and rclone).
- `whatsapp-import` starts `whatsapp-importer` (the only service that receives the backup
  keys) and `media-upload` (rclone into the encrypted store).

A job's start delay (`jitter`) is waited out before its lock is taken, so `--once JOB` is
never refused because a scheduled start is waiting. A job that has never run is not caught
up: it waits for its first scheduled time (so switching the backup module on does not start a
backup there and then, and a first start sends no health summary of a stack still coming up).
The scheduler re-reads `MODULES` and the manifest every minute.

**Generated jobs.** The jobs of an extension are not in `config/jobs.toml`: each run of its description that has a
time schedule becomes a job, with module `ext:<id>`, name `<job>` (default `<id>-<run id>`) and the schedule,
timeout, jitter, catch-up and failure route the run declares (a migrated service keeps today's exactly, and a golden
test compares each field). `scripts/jobs.py` reads `jobs.toml` (the platform's own jobs) and these together, so the
scheduler and the health monitor see one list; a generated job runs while its extension is on, and a `memory` run
also while its source is not paused. A generated job whose name `jobs.toml` already has is left out, not replaced, and the health monitor
reports it (`registry:jobs`).

**Backup additions.** What is backed up comes from the descriptions' `backup` blocks. A host adds its own folders,
which are not Suslik's, in the optional instance file `config/rules/backup-extra.json` (paths only; the format is
`config/rules/backup-extra.example.json`). Nothing of one installation goes into a description or the tracked code
(§5). No file means no additions.

Worth knowing: interval jobs run on minute ticks; in the hour a clock change skips, a job
scheduled in it does not run (and runs twice in a repeated hour).

## 9. The legacy layout

There is one way in: `./install`, which runs `stack/compose.yml` with the scheduler, and every
installation it makes is `hardened`. The code still carries branches for `STACK_LAYOUT=legacy`,
a hand-installed predecessor of this layout (compose files started by hand, systemd user
timers, a shared auth proxy) from before the installer existed. Its compose files and units
are not in this tree, and `./install`, `scripts/stack` and `stack-init.py` refuse to touch
such a host. Where a document says "the older layout", this
is what it means; nothing in it is a recommended configuration, and several of its settings
(`EXEC_MODE=full`, `GATEWAY_GOOGLE_ACTIONS=on`, a trusted subnet instead of one address) are
exactly the ones [SECURITY.md](SECURITY.md) warns about.

## 10. Language

The importers and the people registry have to recognise names, promises and group chats in
the languages their owner writes. English and Russian are built in: transliteration both
ways, diminutive families, case endings, stop words, promise phrases. That is a language
pack, kept in the code and listed file by file in [LANGUAGE_PACK.md](LANGUAGE_PACK.md) with
how to add a language. What depends on one person (folder names, chat-title words, sender
lists) is in `config/rules/` instead (§1).

## 11. Known gaps

| Gap | State |
|---|---|
| `meetings` | the server is Suslik's (`suslik/meetings/`) and has its own tests (the `suslik` workflow), but the install test never runs it: transcription needs real keys ([modules/meetings.md](modules/meetings.md)) |
| `telegram-backup` as a service | compose service and `./install module login telegram`; everything after the export is proven from a synthetic export, the sign-in and the export need a real account ([modules/telegram.md](modules/telegram.md)) |
| Modules on a new install | each module page says what has and has not been proven |
| Images | five are built locally by `./install`; none is published |
| Legacy branches | still in the scripts (§9) |

## 12. The installer

`./install` (`scripts/installer.py`, standard library only) is the one entry point for
setting up, extending and checking an installation. Commands and questions:
[INSTALL.md](INSTALL.md). Decisions:

- **It refuses a legacy host** (§9). Every command stops when `config/instance.env` exists
  and `STACK_LAYOUT` is not `hardened`, like `scripts/stack` and `stack-init.py`.
- **Answers are settings.** There is no installer state: a re-run reads
  `config/instance.env` and the *names* present in `secrets.env` and offers them as
  defaults. The answers file of the non-interactive mode has the same format; a key whose
  name ends in `_KEY`, `_TOKEN`, `_SECRET`, `_PASSWORD` or `_PASSPHRASE` goes to
  `secrets.env`, anything else to `config/instance.env`.
- **One name in, seven settings out.** `derive_identity` fills `OWNER_NAME`,
  `OWNER_FIRST_NAME` and the five lists with the forms that follow from the name, in both
  scripts (a transliteration table each way; Latin → Cyrillic is a guess and is shown for
  editing), plus the nicknames given. The lists stay separate settings (§3).
- **Sizing.** Below 2 GB of memory it stops. Up to 4 GB: Memgraph's own limit
  (`MEMGRAPH_MEMORY_LIMIT_MB`) 512 MB in a 1 GB container (`MEMGRAPH_MEM_LIMIT`) and no browser
  in the gateway image. Then 1024 MB/2 GB, 2048 MB/3 GB, and 4096 MB/6 GB from 16 GB.
- **One data root.** Every data path is placed under one directory, because the scheduler
  and the socket proxy know only the checkout, the vault and the data directory.
- **User ids.** The gateway image runs as uid 1000 and cannot be told otherwise without
  breaking its home directory, so the installing user must be uid 1000 — or root, in which
  case the checkout and the data directories are handed to uid 1000.
- **Network range and port** are chosen on the first run to avoid existing Docker networks
  and a busy 8080.
- **Which keys are enough.** One model key starts the assistant. The graph embeds on the machine (the
  `embedder` service, voyage-4-nano) and extracts with the AI provider's own key, or on a Claude subscription
  with none; a ChatGPT subscription with no API key, or a machine under about 3.8 GB of memory, leaves the
  graph off, and the installer says so instead of failing.
- **Modules** are a table in the installer (`MODULES`): what each adds, which secrets it
  needs, which other modules it needs (`telegram` → `media` → `auth`), and what to do next.
  A test keeps it in step with the manifest, the compose profiles and `docs/modules/`.
  A module may ask for settings when it is added: `logins` asks which password manager and
  that manager's own settings, then prints its setup steps.
- **Doctor** checks print one line per check with the command that fixes a failure.
  The media check writes a random file through the crypt remote, reads it back and verifies
  that the stored bytes differ from the plain ones.

## 13. The public tree and its proof

The repository you are reading is an export. `scripts/publish-export.sh` builds it from the
author's working repository: the tracked files minus `config/publish-exclude.txt` (personal
notes, the legacy layout, one-off scripts), as a new repository with no history. It then runs
gitleaks on the result and fails on a hit.

`scripts/e2e-install-test.sh` installs that tree in a nested Docker daemon with nothing else
from the host and stand-ins for Telegram and the model. What it proves and does not prove is
listed in [INSTALL.md §6](INSTALL.md#6-what-the-install-test-proves).
