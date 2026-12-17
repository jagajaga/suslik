# Compose notes: the release path's jobs

For fd-gate to merge into `stack/compose.yml`, `config/jobs.toml` and the stack tests. All are run-on-demand jobs of
the front-desk image (profile `jobs`; started through `docker-proxy` by `scripts/circles-jobs.sh`), with no
healthcheck, `read_only: true`, `/tmp` as a `noexec` tmpfs, `cap_drop: [ALL]`, `no-new-privileges`, user
`${PUID}:${PGID}`, and no `ports`. `C` is `DATA_DIR/circles`. Every job writes only its own directories.

## The image

- `frontdesk/` (all of it, including `unicode/`, `lang/` and `vectors/`), Python 3.11 or newer.
- Python packages: `cryptography` (pinned as in `requirements-dev.txt`), `anyascii` (the registry's name folding),
  `neo4j` (desk-export and draft-check only use it; the day signer never imports it).
- `openclaw/skills/people-registry/people_names.py` copied in, with `PEOPLE_REGISTRY_CODE` pointing at it.
- `graph-tools/lexicon.py` copied in beside `frontdesk/` (draft-check's `CorpusStats`).

## day-signer (`python daysign.py --serve --heartbeat /tmp/heartbeat`)

A long-running service of the `circles` profile (`experimental-circles` on an experimental instance), not a job: the
circles design §7.4 "Two signers". Nothing starts it through `docker-proxy`.

| | |
|---|---|
| networks | **none** (`network_mode: none`) |
| env | `CIRCLES_DIR=/circles` |
| read-only | `C/anchor`, `C/log`, `C/labels`, `C/calendar`, `C/check-in/flags`, `C/check-in/auto` (`<ask>.json`: the automatic answers it co-signs; of `check-in/` it mounts only these two), `C/pub` |
| read-write | `C/days` (with `days/auto/<ask>.json`), `C/days-head`, `C/digest/horizon`, `C/keys/day-signer`, `C/pub/day-signer`, `C/marks/day-signer`, `C/day-signer` (its private state: the auto ledger, the event versions it showed, its export sequence; backed up) |
| health | the loop touches `/tmp/heartbeat` (tmpfs, noexec); `daysign.py --check /tmp/heartbeat` passes while it is under 120 s old |
| limits | 512 MB, 1 CPU, 64 processes |
| who sees days/ | desk-core read-only; desk-gate never. desk-gate reads both signed export heads, `days-head/` and `release-head/`, read-only: sequence numbers, log heads and validity times, nothing about people |
| cost | about 5 s of one core per full recompute for a year of days and a dozen people; no money; days/ is about 1 KB per person per day |

## desk-export (`python export.py run`)

| | |
|---|---|
| networks | `graph` (Bolt) |
| env | `<<: *graph-env`, `CIRCLES_DIR=/circles`; phase 5: `KEYRING_SOCK=/keyring/kr.sock` |
| read-only | `C/anchor`, `C/log`, `C/registry`, `C/defs`, `C/labels`; phase 5: `C/keyring-sock/desk-export` |
| read-write | `C/release`, `C/release-head`, `C/digest/export`, `C/keys/desk-export`, `C/pub/desk-export`, `C/marks/desk-export`, `C/desk-export` (its private state) |
| limits | 256 MB, 1 CPU |
| when | every 15 minutes, and within a minute of a signed change (`desk-dirty`) |
| cost | seconds per run (one Bolt query for the marked facts, one for person nodes); no money |

## draft-check (`python draftcheck.py`)

| | |
|---|---|
| networks | `graph` (Bolt); no egress, no model |
| env | `<<: *graph-env`, `CIRCLES_DIR=/circles`, `VAULT_DIR=/vault` |
| read-only | `C/anchor`, `C/log`, `C/labels`, `C/registry`, `C/calendar`, `C/check-in`, the vault at `/vault` |
| read-write | `C/check-out`, `C/keys/draft-check`, `C/pub/draft-check`, `C/marks/draft-check` |
| limits | 512 MB (the vault's corpus statistics and notes), 1 CPU |
| when | `desk-dirty`, whenever `check-in/` holds a text with no verdict yet |
| cost | 10-30 s per run on a large vault (it reads every note once); no money |

## Scheduler jobs (`config/jobs.toml`)

- `desk-dirty`: every minute, `scripts/circles-jobs.sh dirty` (stdlib `frontdesk/dirty.py` on the host; it reads
  desk-core's published heads file `C/desk/heads.json` as an untrusted trigger, never the logs).
- `calendar-horizon`: hourly, `scripts/circles-jobs.sh horizon` (`scripts/calendar-export.py --horizon 366 --out
  C/calendar`; the day signer, a service, sees the new fetch itself). The fetch writes only `C/calendar/`.
- The registry snapshot runs as the last step of `link-people.sh` (`scripts/registry-snapshot.py`, writing
  `C/registry/names.json`).
- On the experimental instance (no scheduler, no Google token): `scripts/experimental.py horizon` hourly by cron; the
  day signer runs there as a service of `experimental-circles`.

## Directories to create (`scripts/stack-init.py`)

`days/`, `days-head/`, `digest/horizon/`, `digest/export/`, `release/`, `release-head/`, `check-out/`, `registry/`,
`calendar/`, `day-signer/`, `desk-export/`, and `keys/`, `pub/`, `marks/` for `day-signer`, `desk-export`,
`draft-check`. Not backed up: `days/`, `days-head/`, `release/`, `release-head/`, `digest/`, `check-out/`,
`calendar/`, `registry/`, `marks/`, `keys/` (except as the stack already decides for keys). Backed up, both 700:
`day-signer/`, whose auto ledger must survive a restore, and `desk-export/`, whose `export_seq.json` and
`digest_seq.json` must never go back (a reset export sequence would have the senders refuse every new row as
`older_than_head` until it climbed back).

# Compose notes: desk-core, desk-llm and desk-llm-proxy (feat/circles-core)

Long-running services of the front-desk image, profile `circles` (off by default), with the same hardening as the jobs
above: `read_only: true`, `/tmp` as a `noexec` tmpfs, `cap_drop: [ALL]`, `no-new-privileges`, user `${PUID}:${PGID}`,
no `ports`, `restart: unless-stopped`. `C` is `DATA_DIR/circles`. None of them gets the Bolt password or any other
secret but its own.

## desk-core (`python core.py`)

Each of desk-core, desk-llm and desk-llm-proxy reads exactly what its module's `SETTINGS` table lists (env names,
required or default, and the key files it reads); the env rows below are that table.

| | |
|---|---|
| networks | `desk` (the gateway calls it), `desk-core` (desk-gate calls it), `desk-llm` (it calls desk-llm); phase 4: `federation` |
| env | `CIRCLES_DIR=/circles`, `DESK_LISTEN=<its address on desk>:8790`, `DESK_GATE_LISTEN=<its address on desk-core>:8793` (each its own interface address: unset or a wildcard address stops it), `DESK_LLM_URL=http://desk-llm:8791`, `ASKER_HOST` (the asker site's name, the passkeys' RP ID), `ASK_TTL_DAYS=7`, `AUDIT_DAYS=365`; phase 4: `FRONTDESK_PEERS=peers` |
| read-only | `C/anchor`, `C/pub`, `C/marks`, `C/days`, `C/release`, `C/release-head`, `C/digest`, `C/check-out`, `C/enrol` (the pending component, `enrol/component.json`) |
| read-write | `C/log` (it is the logs' only writer), `C/desk` (circles.db, the sealed audit and its signed head, `heads.json`, `recovery/`; phase 4 `peers.db`), `C/desk-open` (open asks' clear text and cards: tmpfs-like, never backed up), `C/check-in`, `C/keys/desk-core`, `C/pub/desk-core` |
| bearers | `C/keys/suslik-gateway-desk-core/bearer` (the gateway's copy in `DATA_DIR/suslik/keys/desk-core.bearer`), `C/keys/desk-gate-desk-core/bearer`, `C/keys/desk-core-desk-llm/bearer` |
| healthcheck | `python core.py --check`: exit 0 when every listener it has answers HTTP (401 without the bearer is enough), 1 when one does not; it starts nothing |
| limits | 256 MB, 1 CPU, 64 processes |
| cost | idle: one Python process (~40 MB); per ask a few ms plus one desk-llm call; no money of its own |

The gateway: `SUSLIK_DESK_URL=http://desk-core:8790`, `SUSLIK_DESK_BEARER_FILE=/keys/desk-core.bearer`, the gateway on
`desk` too. desk-core publishes `C/desk/heads.json` after every append and every 30 s, the `desk-dirty` trigger above.

## desk-llm (`python llm.py`)

| | |
|---|---|
| networks | `desk-llm` only (desk-core calls it, it calls the proxy) |
| mounts | exactly one: `C/keys/desk-llm` read-only at `/keys`, holding `core.bearer` (desk-core's bearer to it, the same bytes as `C/keys/desk-core-desk-llm/bearer`) and `proxy.bearer` (its bearer to the proxy, the same bytes as `C/keys/desk-llm-desk-llm-proxy/bearer`) |
| env | `DESK_LLM_KEYS=/keys`, `LLM_LISTEN=<its address on desk-llm>:8791` (unset or a wildcard address stops it), `PROXY_URL=http://desk-llm-proxy:8792` |
| healthcheck | `python llm.py --check` |
| limits | 128 MB, 0.5 CPU, 32 processes (one fresh `python -I` worker per request) |
| cost | idle: one Python process; per parse one worker for the length of the provider call |

## desk-llm-proxy (`python llmproxy.py`)

| | |
|---|---|
| networks | `desk-llm` (desk-llm calls it) and `desk-egress` (its only way out: CONNECT to `api.anthropic.com:443`) |
| secrets | `DESK_LLM_API_KEY`, its own scope, to add with the stack: `stack-init.py` `SCOPES["desk-llm"] = ["DESK_LLM_API_KEY"]`, `SCOPE_SERVICES["desk-llm"] = ["desk-llm-proxy"]` (tests/test_extension_scopes.py's goldens move with it). Set on the server only; refused on every staged path already (selfadmin/secret_formats.py `HOST_ONLY`) |
| env | `CIRCLES_DIR=/circles`, `ASKER_HOST`, `ASK_TTL_DAYS=7`, `PROXY_LISTEN=<its address on desk-llm>:8792` (unset or a wildcard address stops it), `PROXY_STATE=/state`, `DESK_EGRESS=desk-egress:<port>` |
| read-only | `C/anchor`, `C/log` (it verifies the askers chain and the owner's `preview` envelopes itself), `C/keys/desk-llm-desk-llm-proxy`, `C/keys/desk-llm-proxy-desk-egress` |
| read-write | `C/keys/desk-llm-proxy`, `C/pub/desk-llm-proxy`, and its served-texts record at `/state` (`C/llm-proxy`: hashes only, pruned after the ask TTL) |
| healthcheck | `python llmproxy.py --check` |
| desk-egress | client `desk-llm-proxy`, bearer file `C/keys/desk-llm-proxy-desk-egress/bearer`, `--allow desk-llm-proxy api.anthropic.com`; it sends `Proxy-Authorization: Basic base64("desk-llm-proxy:" + bearer)` |
| limits | 128 MB, 0.5 CPU |
| cost | Claude Haiku 5.5 per ask: one parse (about 1.5k input and 300 output tokens) plus two translations when the asker's language is not the owner's; well under a cent per ask at the published price; budgets cap asks per person (5 a day and 10 in the first week, then 10 a day and 40 a month) |

## Directories and keys to create (`scripts/stack-init.py`)

`desk/`, `desk-open/` (mode 700), `check-in/`, `enrol/`, `llm-proxy/`, `keys/desk-llm/` (with `core.bearer` and
`proxy.bearer` copied from the two pair bearers), and the bearers above, each generated like `connect.token` when
missing. Component keys are made by each component on its first start (`compkey.load_or_make`) or by
`./install module login circles`. Backed up: everything under `C` except `desk-open/`, `enrol/`, `enrol-in/`,
`enrol-app/`, `check-in/`, `llm-proxy/`, `bearer/` (stack-init makes its token again when missing) and the release
path's directories above that are not (connectors/platform/circles, the circles design §4).

## The genesis (`./install module login circles`)

Runs `python3 frontdesk/genesis.py login` in suslik-connect's image (`stack run --rm --no-deps suslik-connect`, with
`CIRCLES_DIR=$DATA_DIR/circles`). suslik-connect's `GET/POST /v1/logins/circles` reads `SETUP_ORIGIN` from
`config/instance.env` (written by `scripts/setup_boot.py`): on `cloud` and `mac` it writes `anchor/` itself, once.
