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

## desk-gate (`python gate.py`)

A long-running service of the `circles` profile: the askers' and approvers' API behind public-edge (or an
experimental instance's desk-edge), the only front-desk service a browser's request reaches. It holds no policy and
no clear text beyond what it relays; desk-core decides.

| | |
|---|---|
| networks | `desk-public` (`<STACK_NET>.235`, internal: the edge and desk-egress) and `desk-core` (`<STACK_NET>.242`, internal); never `egress`, `graph` or `suslik` |
| env | `CIRCLES_DIR=/circles`, `DESK_QUEUE_DIR`, `DESK_KEY_DIR`, `DESK_ASKER_HOST` (`ASKER_PUBLIC_NAME`: the passkeys' RP ID; empty or not a bare host name, it does not start), `DESK_GATE_LISTEN` (`.235:8790`), `DESK_CORE_URL` (`.243:8792`), `DESK_CORE_BEARER_FILE`, `DESK_EGRESS` (`.236:3128`), `DESK_EGRESS_BEARER_FILE`, `DESK_PUSH_HOSTS` (the Web Push hosts; empty: no notices), `DESK_ASK_TTL_DAYS` |
| read-only | `C/anchor`, `C/log/approvers`, `C/log/askers`, `C/log/release`, `C/release-head`, `C/days-head`, `C/pub` |
| read-write | `C/pub/desk-gate`, `C/keys/desk-gate`, `C/marks/desk-gate`, `C/queue` (its database and heartbeat) |
| bearers | `C/keys/desk-gate-desk-core/bearer` (to desk-core) and `C/keys/desk-gate-desk-egress/bearer` (to desk-egress, used only when `DESK_PUSH_HOSTS` is set), both 0600 in 0700 directories, read-only |
| health | `gate.py --check`: the queue's heartbeat is under 60 s old (and the same asker-host and push-host checks as at start) |
| limits | 256 MB, 0.5 CPU, 256 processes; `read_only`, `/tmp` an 8 MB `noexec` tmpfs, `cap_drop: [ALL]`, user `${PUID}:${PGID}` |
| cost | no money; CPU in proportion to askers' requests (a passkey signature check per signed request); `C/queue/gate.db` holds answers in transit until each ask closes (`DESK_ASK_TTL_DAYS` plus a random offset within a slot), push subscriptions and its released-dates ledger |

## desk-egress (`python3 stack/cxegress/proxy.py --static`)

A long-running service of the `circles` profile: the front desk's only way out. Compose's own command is
`python3 stack/cxegress/proxy.py` (the shared proxy of cx-egress and federation, which reads no environment), in
static mode: desk-llm-proxy may reach `api.anthropic.com` only, desk-gate only the `DESK_PUSH_HOSTS` (and nothing when
that is empty), and federation any public host on 443, with at most 64 tunnels, only while its bearer exists (module
`federation`). `tests/e2e/circles_egress.py`, the e2e run's resolver for its stand-in provider, is test-only: no
compose file, overlay or image carries it (`tests/test_circles_e2e_egress.py`).

| | |
|---|---|
| networks | `desk-public` (`<STACK_NET>.236`, for desk-gate and federation), `desk-llm` (`<STACK_NET>.253`, for desk-llm-proxy), `egress` (out); it listens on its two stack addresses only (`:3128`), never on `egress` |
| env | `CX_EGRESS_REFUSE` (extra refused networks, passed as `--refuse`), `DESK_PUSH_HOSTS` (desk-gate's `--allow` list), `SUSLIK_PUBLIC_NAME`, `SUSLIK_FALLBACK_NAME` and `FEDERATION_PUBLIC_NAME` (each set one a `--refuse-name`), `ASKER_PUBLIC_NAME` (a `--refuse-name` only beside federation's client), `PYTHONUNBUFFERED`, `PYTHONDONTWRITEBYTECODE`; the proxy itself reads none of them, the shell in compose's command turns them into arguments |
| own address | each `--refuse-name` is looked up at start and every 5 minutes, through the resolver only; every A and AAAA answer is refused to every client as a /32 or /128. A failed lookup keeps the last good set. Until a name has answered once, every CONNECT is refused (503, nothing dialled), the log says `desk-egress: refusing all: public name not yet resolved` once, and the healthcheck fails; it logs again when the name resolves. If a public name sits behind a CDN, its addresses are the CDN's: refusing them also refuses any peer on the same CDN address. That is accepted, as it fails closed |
| read-only | the code from the checkout: `stack/cxegress/proxy.py`, `selfadmin/domains.py`, `connectors/engine`, `connectors/schema.json` (image: the scheduler's) |
| bearers | `C/keys/desk-llm-proxy-desk-egress` at `/bearers/desk-llm-proxy` and `C/keys/desk-gate-desk-egress` at `/bearers/desk-gate`, `C/keys/desk-egress-federation` at `/bearers/federation` (empty until module federation makes it), read-only; a client without its bearer (`Proxy-Authorization`) is refused with 407 |
| health | `proxy.py --check /tmp/heartbeat`: the heartbeat (written every 30 s) is under 90 s old and does not say `refusing all` |
| limits | 128 MB, 0.5 CPU, 64 processes; `read_only`, `/tmp` a 1 MB `noexec` tmpfs, `cap_drop: [ALL]`, user `${PUID}:${PGID}` |
| cost | no money of its own (the provider's bill is desk-llm-proxy's calls); one tunnel per call |

## day-signer (`python daysign.py --serve --heartbeat /tmp/heartbeat`)

A long-running service of the `circles` profile (`experimental-circles` on an experimental instance), not a job: the
circles design §7.4 "Two signers". Nothing starts it through `docker-proxy`.

| | |
|---|---|
| networks | **none** (`network_mode: none`) |
| env | `CIRCLES_DIR=/circles` |
| read-only | `C/anchor`, `C/log`, `C/labels`, `C/calendar`, `C/check-in/flags` (desk-core's flag requests) and `C/check-in/auto` (`<ask>.json`: the automatic answers it co-signs; of `check-in/` it mounts only these two), `C/pub` |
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
| read-only | `C/anchor`, `C/log`, `C/registry`, `C/defs`, `C/labels`; phase 5: `C/keyring-sock/desk-export`; code the image does not carry: `openclaw/skills/people-registry/people_names.py` at `/people-registry/` (desk_people folds names with it; anyascii is in the image) |
| read-write | `C/release`, `C/release-head`, `C/digest/export`, `C/keys/desk-export`, `C/pub/desk-export`, `C/marks/desk-export`, `C/desk-export` (its private state) |
| limits | 256 MB, 1 CPU |
| when | every 15 minutes, and within a minute of a signed change (`desk-dirty`) |
| cost | seconds per run (one Bolt query for the marked facts, one for person nodes); no money |

## draft-check (`python draftcheck.py`)

| | |
|---|---|
| networks | `graph` (Bolt); no egress, no model |
| env | `<<: *graph-env`, `CIRCLES_DIR=/circles`, `VAULT_DIR=/vault` |
| read-only | `C/anchor`, `C/log`, `C/labels`, `C/registry`, `C/calendar`, `C/check-in`, the vault at `/vault`; code the image does not carry: `openclaw/skills/people-registry/people_names.py` at `/people-registry/`, `graph-tools/lexicon.py` at `/graph-tools/` (its CorpusStats tells a common word from a rare one) |
| read-write | `C/check-out`, `C/keys/draft-check`, `C/pub/draft-check`, `C/marks/draft-check` |
| limits | 512 MB (the vault's corpus statistics and notes), 1 CPU |
| when | `desk-dirty`, whenever `check-in/` holds a text with no verdict yet |
| cost | 10-30 s per run on a large vault (it reads every note once); no money |

## Scheduler jobs (`config/jobs.toml`)

- `desk-dirty`: every minute, `scripts/circles-jobs.sh dirty` (stdlib `frontdesk/dirty.py` on the host; it reads
  desk-core's published heads file `C/desk/heads.json` as an untrusted trigger, never the logs). It starts nothing
  before the genesis or while desk-core is not running; after a restore, while a reader waits for the owner's
  signature, it starts that reader every 10 minutes or when the heads move.
- `calendar-horizon`: hourly, `scripts/circles-jobs.sh horizon` (`scripts/calendar-export.py --horizon 366 --out
  C/calendar`; the day signer, a service, sees the new fetch itself). The fetch writes only `C/calendar/`.
- The registry snapshot runs as the last step of `link-people.sh` (`scripts/registry-snapshot.py`, writing
  `C/registry/names.json`).
- Each run ends in `C/jobs/<job>.json` (`frontdesk/job_status.py`), which desk-core mounts read-only. desk-export and
  draft-check exit 4 when they sign nothing because something is missing: that is no success.
- Each container carries the label `me.jagajaga.suslik.circles-job=<job>` beside compose's own project label. By the two,
  and under the job's lock, the script finds and removes what a timed-out or killed run left: before the next start and
  after each run. Nothing else is ever removed.
- On an experimental instance (no scheduler, no Google token) cron starts `scripts/experimental.py desk-dirty`, `names`
  and `horizon` (docs/CHANNELS.md "The scheduled jobs"), and the last two are the one-off container `desk-inputs` of its
  settings fragment; the day signer runs there as a service of `experimental-circles`.

## Directories to create (`scripts/stack-init.py`)

`days/`, `days-head/`, `digest/horizon/`, `digest/export/`, `release/`, `release-head/`, `check-out/`,
`check-in/auto/` and `check-in/flags/` (700: the day signer's two binds, made before Docker would make them as root),
`registry/`, `calendar/`, `jobs/`, `day-signer/`, `desk-export/`, and `keys/`, `pub/`, `marks/` for `day-signer`,
`desk-export`, `draft-check`. Not backed up: `days/`, `days-head/`, `release/`, `release-head/`, `digest/`,
`check-out/`, `calendar/`, `registry/`, `jobs/`, `marks/`, `keys/` (except as the stack already decides for keys). Backed up,
both 700: `day-signer/`, whose auto ledger must survive a restore, and `desk-export/`, whose `export_seq.json` and
`digest_seq.json` must never go back (a reset export sequence would have the senders refuse every new row as
`older_than_head` until it climbed back).

## The edges' rate limit (public-edge, desk-edge)

- Image: `stack/public-edge` (Caddy 2.11.9 and `github.com/mholt/caddy-ratelimit`, both pinned in its go.mod and
  go.sum; builder and runtime by digest), used by public-edge and by an experimental instance's desk-edge.
- Caddy upgrades: caddy is bumped via stack/public-edge; set compose's caddy lines to the same pin in that PR
  (test_only_the_two_proxies_publish_ports). Dependabot's docker-compose entry ignores caddy, so it never opens a
  compose-only Caddy pull request that could not pass.
- The limit: one `rate_limit` zone on `/v1/*` in the shared `asker_page` snippet, keyed on `{client_ip}`; 429 answers
  `{"error":"rate"}`, which the page words as `asker.rate`. `tests/test_public_edge_live.py` proves it on the built
  image (CI's image job).
- `trusted_proxies static <STACK_NET>.113/32` with `trusted_proxies_strict`: on desk-edge always, on public-edge only
  with `SUSLIK_TLS=external`, never when public-edge faces the internet itself. `<STACK_NET>.113` is the `public`
  network's gateway, the address a request from the host's loopback arrives from through Docker's port forward:
  measured on Docker 29.10 with the userland proxy on (the default). With `userland-proxy: false`: not measured.
- Any process on the host that can reach desk-edge's loopback port (`EXPERIMENTAL_ASKER_PORT`) can set
  X-Forwarded-For and so pick the address it is counted as. That is accepted: the host is trusted (§3).

## desk-llm's bearers (`keys/desk-core-desk-llm/bearer`, `keys/desk-llm-desk-llm-proxy/bearer`)

Each is 0640 in a 0750 directory, both the installation's user and group, rather than 0600: two processes read each
file, desk-core or desk-llm-proxy as `PUID` and desk-llm as nobody (65534, §13), so desk-llm gets the installation's
group (`group_add: ["${PGID}"]`). Its only mounts are those two files (`/keys/core.bearer`, `/keys/proxy.bearer`), so
the group reaches nothing else; no other service mounts them but desk-core and the proxy (read-only), and no other user
on the host can read them.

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
| env | `CIRCLES_DIR=/circles`, `DESK_LISTEN=<its address on desk>:8791`, `DESK_GATE_LISTEN=<its address on desk-core>:8792` (each its own interface address: unset or a wildcard address stops it), `DESK_LLM_URL=http://<desk-llm's address>:8793`, `ASKER_HOST` (the asker site's name, the passkeys' RP ID), `ASK_TTL_DAYS=7`, `AUDIT_DAYS=365`; `FRONTDESK_PEERS` (`peers` while module `federation` is on, set by scripts/stack; empty: no peers routes) and `FEDERATION_URL` (`http://<STACK_NET>.228:8461`) |
| read-only | `C/anchor`, `C/pub`, `C/marks`, `C/days`, `C/release`, `C/release-head`, `C/digest`, `C/check-out`, `C/enrol` (the pending component, `enrol/component.json`) |
| read-write | `C/log` (it is the logs' only writer), `C/desk` (circles.db, the sealed audit and its signed head, `heads.json`, `recovery/`; phase 4 `peers.db`), `C/devices` (the devices' key-agreement keys and the wrapped audit keys, PROTOCOL.md §14; no other service mounts it; backed up), `C/desk-open` (open asks' clear text and cards: tmpfs-like, never backed up), `C/check-in`, `C/keys/desk-core`, `C/pub/desk-core` |
| bearers | `C/keys/suslik-gateway-desk-core/bearer` (the gateway's copy in `DATA_DIR/suslik/keys/desk-core.token`), `C/keys/desk-gate-desk-core/bearer`, `C/keys/desk-core-desk-llm/bearer`, `C/keys/federation-local/bearer` (to federation; missing or empty: the peers routes answer 503 and the rest goes on) |
| healthcheck | `python core.py --check`: exit 0 when every listener it has answers HTTP (401 without the bearer is enough), 1 when one does not; it starts nothing |
| limits | 256 MB, 1 CPU, 64 processes |
| cost | idle: one Python process (~40 MB); per ask a few ms plus one desk-llm call to read it and one to draft its answer (from its reader thread, never holding up a card); no money of its own |

The gateway: `SUSLIK_DESK_URL=http://<desk-core's address on desk>:8791` (set by `scripts/stack` while the front desk is on, else
empty), `SUSLIK_DESK_BEARER_FILE=/keys/desk-core.token`, the gateway on `desk` too. desk-core publishes `C/desk/heads.json` after every append and every 30 s, the `desk-dirty` trigger above.

## desk-llm (`python llm.py`)

| | |
|---|---|
| networks | `desk-llm` only (desk-core calls it, it calls the proxy) |
| mounts | exactly one: `C/keys/desk-llm` read-only at `/keys`, holding `core.bearer` (desk-core's bearer to it, the same bytes as `C/keys/desk-core-desk-llm/bearer`) and `proxy.bearer` (its bearer to the proxy, the same bytes as `C/keys/desk-llm-desk-llm-proxy/bearer`) |
| env | `DESK_LLM_KEYS=/keys`, `LLM_LISTEN=<its address on desk-llm>:8793` (unset or a wildcard address stops it), `PROXY_URL=http://<desk-llm-proxy's address>:8794` |
| healthcheck | `python llm.py --check` |
| limits | 128 MB, 0.5 CPU, 32 processes (one fresh `python -I` worker per request) |
| routes | `POST /v1/parse {text_obj, signature}` and `POST /v1/draft {text_obj, signature, rows, manifest, hisdays, parse}`, each forwarded unchanged to the same path of the proxy; any other field is refused (400) |
| cost | idle: one Python process; per parse or draft one worker for the length of the provider call |

## desk-llm-proxy (`python llmproxy.py`)

| | |
|---|---|
| networks | `desk-llm` (desk-llm calls it) and `desk-egress` (its only way out: CONNECT to `api.anthropic.com:443`) |
| model | the owner's Claude subscription when the installation runs on it (`AI_PROVIDER` or, from before it, `GRAPH_LLM_PROVIDER` is `claude-subscription`): OpenClaw's token as a Bearer, read read-only and again whenever OpenClaw changes it, the oauth beta and the Claude Code identity before the pinned prompt (both pinned in llmproxy.py), every call under the cap every caller of the subscription shares (no call while it holds a 429's back-off, the hard stop or a rejected status; the graph's own share is not the desk's). A hold, a 429, a rejected status or no token is the subscription's refusal: with `DESK_LLM_API_KEY` set, the key is its fallback and gets that same request, once (llmproxy.Providers; the key's request has no identity block and no beta, and the same pinned prompt and THINKING_OFF setting); without it, or when the key refuses too, the provider's refusal (503): the ask is not served and may be asked again, never in a loop. Any other refusal (401, 403, 5xx, a timeout, a failed connection) never switches. Each answer is logged with who gave it (the subscription or `DESK_LLM_API_KEY`), never a key. Not on the subscription: `DESK_LLM_API_KEY` alone; neither, and it does not start |
| secrets | `DESK_LLM_API_KEY` (optional; with the subscription, its fallback), its own scope, to add with the stack: `stack-init.py` `SCOPES["desk-llm"] = ["DESK_LLM_API_KEY"]`, `SCOPE_SERVICES["desk-llm"] = ["desk-llm-proxy"]` (tests/test_extension_scopes.py's goldens move with it). Set on the server only; refused on every staged path already (selfadmin/secret_formats.py `HOST_ONLY`) |
| env | `CIRCLES_DIR=/circles`, `ASKER_HOST`, `ASK_TTL_DAYS=7`, `PROXY_LISTEN=<its address on desk-llm>:8794` (unset or a wildcard address stops it), `PROXY_STATE=/circles/llm-proxy`, `DESK_EGRESS=desk-egress:<port>`, `AI_PROVIDER`, `GRAPH_LLM_PROVIDER`, `OPENCLAW_DB=/oc-state/openclaw.sqlite`, `SUBSCRIPTION_CAP_STATE=/subcap/state.json`, `SUBSCRIPTION_HARD_STOP`, `DRAFT_MODEL` (the owner's `DESK_DRAFT_MODEL`, default `claude-sonnet-5-5`: the Claude model that writes the drafts; a name that is not a Claude model's stops it) |
| read-only | `C/anchor`, `C/log` (it verifies the askers chain and the owner's `preview` envelopes itself), `C/days-head` and `C/release-head` (the two release signers' signed heads only: sequence numbers, log heads and validity times, nothing about people; every row a draft is written from must be fresh against them), `C/keys/desk-llm-desk-llm-proxy`, `C/keys/desk-llm-proxy-desk-egress`; OpenClaw's state at `/oc-state` (`OPENCLAW_CONFIG_DIR/state`; on an experimental instance, which has no assistant, the main instance's `EXPERIMENTAL_OF_ASSISTANT_DIR/state`); code the image does not carry, at its checkout path: `suslik/meetings/server/app/claude_subscription.py`, `graphiti-feeder/subscription_cap.py` |
| read-write | `C/keys/desk-llm-proxy`, `C/pub/desk-llm-proxy`, and its record of the asks it served at `PROXY_STATE` (`C/llm-proxy`, the stack mounts it at `/circles/llm-proxy`: hashes only, pruned once an ask's signature is past the ask TTL); the subscription cap's state, `./data/graph-subcap` at `/subcap` (stack-init makes it for `PUID`; one it cannot write is said in the log, and its holds are still read) |
| healthcheck | `python llmproxy.py --check` |
| desk-egress | client `desk-llm-proxy`, bearer file `C/keys/desk-llm-proxy-desk-egress/bearer`, `--allow desk-llm-proxy api.anthropic.com`; it sends `Proxy-Authorization: Basic base64("desk-llm-proxy:" + bearer)` |
| limits | 128 MB, 0.5 CPU |
| cost | Claude Haiku 5.5 per ask: one parse (about 1.5k input and 300 output tokens) plus two translations when the asker's language is not the owner's; well under a cent per ask at the published price. Plus one draft per ask on `DRAFT_MODEL` (at most 700 output tokens, a context of at most 14 day rows, 4 trips and 20 quotes of 500 characters, about 6k tokens), again only when the facts change, at most 3 per ask; on the subscription no money per call, from the allowance all of Suslik shares. Budgets cap asks per person (5 a day and 10 in the first week, then 10 a day and 40 a month) |

## Directories and keys to create (`scripts/stack-init.py`)

`desk/`, `desk-open/` (mode 700), `check-in/`, `enrol/`, `llm-proxy/`, `keys/desk-llm/` (with `core.bearer` and
`proxy.bearer` copied from the two pair bearers), and the bearers above, each generated like `connect.token` when
missing. Component keys are made by each component on its first start (`compkey.load_or_make`) or by
`./install module login circles`. Backed up: everything under `C` except `desk-open/`, `enrol/`, `enrol-in/`,
`enrol-app/`, `check-in/`, `queue/`, `log/names/`, `llm-proxy/`, `bearer/` (stack-init makes its token again when
missing) and the release path's directories above that are not (connectors/platform/circles, the circles design §4).

## circles-setup (`python circles_setup.py`)

An experimental instance's only (`stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml`), where suslik-connect is off: it
takes the app's genesis bundle from the gateway and leaves it for the login in the terminal. No `up` starts it:
`./install module login circles` does, beside `circles-login` (`genesis.py login`, the whole of `C`, no network), and
removes both at the end, also on Ctrl-C. It ends by itself after 46 minutes.

| | |
|---|---|
| networks | `desk` (the gateway calls it) |
| env | `CIRCLES_DIR=/circles`, `SETUP_LISTEN=<its address on desk>:8795` |
| read-only | `C/enrol` (the open session), `C/keys/suslik-gateway-circles-setup` |
| read-write | `C/enrol-in` (the app's bundle, for the login to check) |
| bearers | `C/keys/suslik-gateway-circles-setup/bearer` (the gateway's copy in `DATA_DIR/suslik/keys/circles-setup.token`) |
| healthcheck | `python circles_setup.py --check` |
| limits | 96 MB, 0.25 CPU, 64 processes |

## circles-enrol (`python circles_setup.py --app`)

An experimental instance's app path (`CIRCLES_ENROL=app`, written on the host only), as suslik-connect is elsewhere, on
circles-setup's address with its bearer. `scripts/experimental.py front-desk` starts it while `C/anchor` holds no
genesis; a login in the terminal removes it while it runs and starts it again after, when circles is still not set up.
It hands out the first-use secret, checks the app's bundle, writes `C/anchor` once and ends as soon as a genesis is
there. Set up already, or without the setting, it serves nothing. `scripts/stack config` never lists it (its profile is
`experimental-off`), so `./install set CIRCLES_ENROL=...` removes it by name and starts it again only for `app` while
not set up; `./install module login circles --reset-approvers` writes `CIRCLES_ENROL=terminal` and removes it.

| | |
|---|---|
| networks | `desk`, circles-setup's address |
| env | `CIRCLES_DIR=/circles`, `SETUP_LISTEN` (circles-setup's), `CIRCLES_ENROL` |
| read-only | `C/enrol` (a login's session comes first), `C/keys/suslik-gateway-circles-setup`, `C/pub` |
| read-write | `C/enrol-app` (its first-use secret), `C/anchor`, `C/devices`, `C/marks` and `C/digest` (a genesis written after a reset clears the old marks and questions) |
| healthcheck | `python circles_setup.py --check` |
| limits | 96 MB, 0.25 CPU, 64 processes |

## The genesis (`./install module login circles`)

Runs `python3 frontdesk/genesis.py login` in suslik-connect's image (`stack run --rm --no-deps suslik-connect`, with
`CIRCLES_DIR=$DATA_DIR/circles`); on an experimental instance in the front desk's own (circles-setup, above).
suslik-connect's `GET/POST /v1/logins/circles` reads `SETUP_ORIGIN` from
`config/instance.env` (written by `scripts/setup_boot.py`) and `CIRCLES_ENROL` (written by `./install module add
circles`; the setup page cannot): on `cloud` and `mac`, or with `CIRCLES_ENROL=app`, it writes `anchor/` itself, once.
`./install module status circles` (`genesis.py status`, where the login runs) says whether it is set up, with the
set-up number the app shows in Settings.
Either way the genesis devices' key-agreement keys go to `devices/` first (PROTOCOL.md §14).
