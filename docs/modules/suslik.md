<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# Module `suslik`: the Suslik server

The apps' gateway: chats, the inbox and pairing. It runs as the service `suslik-gateway` in
`stack/compose.yml`, built from `suslik/`, on its own internal network `suslik` (shared only with
the assistant, the graph tools and the meetings service). It publishes no port itself. It is public
over HTTPS when `SUSLIK_PUBLIC_NAME` is set, and only it is: the secrets panel, the graph viewer and the rest of the stack
stay bound to the machine.

```
./install module add suslik
./install module login suslik
```

**State: experimental.** Pairing and the gateway are tested; Google push is off on
self-built servers (no Firebase key).

## Pairing an app

`./install module login suslik` asks the running server for a pairing code and prints two links that
carry it, with the time it runs out: a link to open on the phone (`https://<name>/pair?code=...`) and
the app link (`suslik://pair?server=<name>&code=...`). On a Mac, paste the app link into the sign-in
screen's server field. The code is not printed on its own: neither app has a field to type it into. A code is
valid for 15 minutes, works once per device and for up to five devices. Ten wrong attempts in ten
minutes from one address are refused for a while. Run the command again for a fresh code.

## Signing in again

The owner can always sign back in on a new phone without a code: user name `owner`, the password
and the authenticator (TOTP) shown once on the setup page's done screen. The server stores neither
in the clear.

## Keys and settings

The server reads its keys as files in `<data>/suslik/keys` (mode 600), written by
`scripts/stack-init.py` from `secrets.env`: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`TELEGRAM_BOT_TOKEN` and `UPLOAD_TOKEN`. The secret it shares with the assistant's notify skill is made
once and copied into the assistant's `credentials/`. A changed key file restarts only `suslik-gateway`.

It follows `AI_PROVIDER`, `AI_MONTHLY_LIMIT_USD` and `GRAPH_STATE` from `config/instance.env`, and
reads the assistant's spend ledgers to warn before the monthly limit.

## Connections: what the apps do instead of a terminal

A server made from the setup page is run from the apps. **Settings ▸ Connections** connects Gmail and
Calendar (Google's consent in the browser), the WhatsApp backup (Google's sign-in in the app), the
Telegram account (the QR code shown in the app), the Telegram bot (its BotFather token) and switches
meeting notes and Tailscale on. **Settings ▸ Secrets** sets and changes the API keys (each change
signed on the device, which is set up once with the authenticator code).

Behind them is the connector, service `suslik-connect` (`scripts/connector.py`): the scheduler's image
with the scheduler's powers (the checkout, the data directory, the Docker proxy). It does what
`./install secret`, `./install module add` and `./install module login` do, without their questions:
images are pulled by digest through the proxy, never built, and only the module's new services are
started. A server that builds its own images (a pre-release has no `images.lock`) built them at setup,
one at a time, for every module the apps switch on; the Telegram backup's image installs the release's
prebuilt Go tools (`setup.sh` fetched them; compiling them needs about 3 GB of memory). An image that
is missing is said when its module is switched on. A key change recreates only the running services that read the
key; when Docker refuses, the app's message and the connector's log (`scripts/stack logs suslik-connect`)
say why. Only the Suslik server reaches it, on a network of the two alone (`connect`), with the bearer
`<data>/suslik/keys/connect.token`. The API: `suslik/docs/API.md`, "Connections". On a server with the
web panel (`SECRETS_PANEL_URL`), Settings ▸ Secrets uses the panel as before.

## Meetings

Meetings start off: they need an ElevenLabs key. Settings ▸ Connections ▸ Meeting notes in the apps,
or `./install module add meetings` (with `ELEVENLABS_API_KEY` set), turns them on and the installer points the server at the meetings service
(`SUSLIK_MEETINGS_URL=http://meeting-sync:8000`); the setup shows an Inbox item until then.

## Subscription sign-in

The setup page can sign the assistant in with a Claude Pro or Max subscription instead of an API key.
It shows a link to Claude; open it, sign in, and paste the code Claude shows back into the page. The
sign-in is stored only in the assistant, never in the setup answers or a log. A subscription token
lasts a year; Claude's weekly limits apply to it, so heavy use can pause the assistant until the limit
resets.

**Failover to an API key (optional, off by default).** For installs with both a Claude subscription and
an Anthropic API key, `scripts/anthropic_failover.py` moves the assistant to the key when the subscription
hits its usage limit (two 429 probes in a row), and back when the subscription answers again; never during
a live call, and the owner is told each time. It is a host job (`anthropic-failover` in `config/jobs.toml`,
`runner = "host"`) that `./install` does not set up: switch it on with `ANTHROPIC_FAILOVER=on` in
`config/instance.env` and run `python3 scripts/anthropic_failover.py run` every minute from a systemd user
timer or cron on the host. `python3 scripts/anthropic_failover.py status` shows where it stands.

### One AI account for the whole assistant

On an existing Linux install the owner can use **Connections → AI account** or a private terminal.
The web installer still offers Claude sign-in and API keys. This feature is experimental.

| Mode | Account | Model |
| --- | --- | --- |
| `codex` | ChatGPT subscription, signed in through OpenClaw | GPT-6.3 Astra with Codex |
| `claude` | Existing Claude subscription | Claude Opus 5.5 |
| `claude-key` | Anthropic API key | Claude Opus 5.5 |
| `codex-key` | OpenAI API key | GPT-5.5 with OpenClaw |

The selection covers the main assistant, subagents, scheduled assistant tasks, live text reasoning,
chat organization, meeting summaries and memory work including mail classification, graph extraction,
salience and consolidation. Speech, embeddings, image processing and other specialized services keep
their own engines. The switch disables automatic Anthropic failover and removes previous per-chat
model and account overrides. API modes can bill for background work as well as messages.

1. Update the checkout and service images together. An old gateway or memory service will stop the
   switch. Have the chosen API key configured in the gateway or use a subscription.
2. As the deployment user in the live project directory, run `python3 scripts/ai_switch.py install-worker`
   once. This starts a systemd user service for local text requests. The service uses a private Unix
   socket and has no network listener. Keep the systemd user manager running after logout.
3. To enable the app control, run `python3 scripts/ai_control.py install` as the same user. Set
   `SUSLIK_AI_CONTROL_DIR` to the absolute path of `~/.local/state/suslik/ai-control` in
   `config/instance.env` and recreate suslik-gateway. Only that gateway gets the control socket.
   The owner’s app opens a single-use link valid for ten minutes. Keep it private.
4. In Connections → AI account choose My ChatGPT subscription → Connect Codex. Enter the code on OpenAI’s site.
   Return to the same tab, choose Continue and confirm the switch. Connecting alone keeps the existing
   selection. The browser session lasts 30 minutes. Reopen Connections if it expires.

**Terminal alternative after step 2**

1. Run `python3 scripts/ai_switch.py plan codex` to preview settings. Replace `codex` with any mode above.
2. When no live call or import is running, run `python3 scripts/ai_switch.py use codex`.
   **This stops the assistant during sign-in.** Follow the device prompt in your own browser.
   Keep the terminal open. Never send a device code or key in chat. A saved matching profile is reused.
3. Check `python3 scripts/ai_switch.py status` for the selection and job count.

Each switch uses a model probe, checks the account order and updates scheduled jobs. On an error
the command attempts to restore the previous settings and job bindings. If recovery fails, inspect
the private backup under `~/.local/state/suslik/ai-switch/` on the host. A backup may contain
credentials. Keep it private. A failed switch can leave a newly connected account saved.

### Switch circle

In Connections → AI account, choose an account for all tasks first. Open Switch circle, add connected accounts and order them. Automatic switching starts off. Enable it and save to rotate when OpenClaw reports a usage limit or a provider outage. Including API keys requires explicit billing consent. The list wraps around, skipping unavailable accounts. If every alternative is blocked, the current account stays selected. A manual selection outside the list pauses rotation. The check runs every 20 seconds. A switch restarts the assistant, so interrupted requests may need to be sent again.

## No Google push

A self-built server has no Firebase key, so there is no push through Google. The apps fetch new
messages in the background instead, by asking the server for what is new.

## Behind a front door of the host's own

An install made by `./install` reaches the server through `public-edge` and needs none of this. A host that
already has a reverse proxy and a login portal (for example an auth gateway's Caddy and Authelia, as
`suslik/deploy/docker-compose.yml` runs it) sets these in `config/instance.env`. Each one left empty is what
every other install runs with.

| Setting | What it does | Empty |
|---|---|---|
| `SUSLIK_PUBLIC_ORIGIN`, `SUSLIK_BASE_PATH` | the address the apps use and the path under it | `https://SUSLIK_PUBLIC_NAME`, no path |
| `SUSLIK_TRUSTED_PROXIES` | who may set `X-Forwarded-For` (the front door's name) | `public-edge` |
| `SUSLIK_OWNER_NAME` | the owner's name in the apps | `OWNER_NAME` |
| `SUSLIK_AUTH_NETWORK` | a docker network outside the stack that the services the front door proxies to also join, so it reaches them there by name: `suslik-gateway:8000` and `openclaw-gateway:18789`, with `auth` on `graph-ui:8000`, with `media` on `media-proxy:8000` (below) | not joined |
| `AUTHELIA_URL`, `AUTHELIA_HOST`, `AUTHELIA_ALLOWED_USERS` | owner sign-in with the portal's account (its address with path, its cookie's host name, the accounts allowed) | off |
| `SUSLIK_APP_CERT_SHA256` | the signing certificates of the owner's own APK builds, for passkeys | the published APK's only |
| `SUSLIK_FCM_KEY_HOST_FILE`, `SUSLIK_FCM_DIR` | Google push: the Firebase key file, mounted read-only as `/fcm/firebase-service-account.json` (`SUSLIK_FCM_DIR` defaults to `/fcm` once the file is set) | no push |
| `SUSLIK_APNS_KEY_HOST_FILE`, `SUSLIK_APNS_KEY_ID`, `SUSLIK_APNS_TEAM_ID`, `SUSLIK_APNS_TOPIC`, `SUSLIK_APNS_SANDBOX` | Apple push for the iPhone app: the APNs `.p8` key file, mounted read-only as `/apns/AuthKey.p8`, its key id and team id; the topic defaults to `me.jagajaga.suslik.ios`, `SANDBOX=1` only for Xcode builds | no iPhone push |
| `SUSLIK_TELEGRAM_MIRROR` | the owner's chats mirrored into his DM with the bot; `0` = off | on |
| `SUSLIK_TELEGRAM_BACKUP_HOST_DIR` | the Telegram backup's home: `data/messages` and `config/users.json`, read-only at `/tg`, for the dossiers | no Telegram index |
| `SUSLIK_TELEGRAM_BUSINESS_HOST_DIR` | the Telegram Business store's folder, at `/tg-business` (read-write: SQLite's `-shm` file) | not mounted |
| `SUSLIK_MAC_TOOLS_TOKEN_FILE`, `SUSLIK_ELEVENLABS_KEY_FILE` | key files in the container (`/keys/...`) | `/keys/mac-tools.token`; read aloud off |
| `SUSLIK_EMBEDDER_URL` | Tidy up's embedder; it must answer on one of the server's networks (the stack's `embedder` is on `graph` only) | off |
| `SUSLIK_SECRETS_PANEL_URL`, `SUSLIK_SECRETS_PANEL_TOKEN_FILE`, `SUSLIK_SECRETS_PANEL_PUBLIC_URL` | Settings ▸ Secrets through a web panel's JSON API: its address, its bearer token file, the page the apps open | the connector |
| `SUSLIK_WORKSPACE_DIR`, `SUSLIK_AGENT_WORKSPACE_DIR`, `SUSLIK_AGENT_VAULT_DIR` | the bot's workspace documents in the note viewer (`/oc-workspace`), and where the bot sees its workspace and the vault | off; `/home/node/.openclaw/workspace`, `/vault` |
| `SUSLIK_MEMORY_IMPORT_AI` | who pays for the memory import: `subscription` or `api-key` | told by the owner's cap |
| `SUSLIK_DRAWINGS` | `1`: the bot draws in its answers in app chats (`openclaw/skills/rich-answers`); an app that is too old shows a drawing as code, so switch it on once every app in use is new enough | off |
| `SUSLIK_TRACE_EVENTS` | `1`: streaming timings and sizes in the log | off |
| `SUSLIK_BOT_PORT`, `OPENCLAW_AGENT_ID` | the bot's notifications listener, the OpenClaw agent | `8002`, `main` |
| `EXPERIMENTAL_OF_DATA_DIR`, `EXPERIMENTAL_OF_ASSISTANT_DIR`, `EXPERIMENTAL_OF_PROJECT`, `EXPERIMENTAL_GATEWAY_PORT` | this install is an experimental instance beside a main one on the same machine: the main instance's `DATA_DIR`, assistant home and compose project (read-only, and its live-call check), and the loopback port of this gateway. Only memgraph, graph-tools and the gateway run, the graph is loaded from the main instance's snapshot, and the gateway serves the experimental apps (docs/CHANNELS.md, `scripts/experimental.py`) | a normal install |

**The front door's network.** With `SUSLIK_AUTH_NETWORK` set, the front door joins none of the stack's networks:
the stack's services join its network instead, with every start and recreate, so a reboot or a recreated proxy
loses nothing. Its Caddyfile's upstreams are the service names above. `secrets-panel` is not among them: it answers
only the stack's own `edge`, and a front door with a panel of its own already has a `secrets-panel` on that network.
A name on that network belongs to every container that answers to it, so no other container there may be called
`suslik-gateway`, `openclaw-gateway`, `graph-ui` or `media-proxy`.
The Suslik server shares that network with the assistant too, so it asks for `openclaw-gateway.suslik`, an alias the
assistant has on the stack's `suslik` network only: it always connects from its pinned `STACK_NET.162`, never from
its address on the front door's network, which changes with every recreate.

The assistant takes the signed-in owner from the `Remote-User` header of a trusted proxy only, and it trusts
addresses, not names. `GATEWAY_TRUSTED_PROXIES` therefore holds the front door's own address on that network, a
single address and never the network's subnet (every container on it could then sign in as the owner;
`docs/SECURITY.md`), and with `suslik` on also the Suslik server's (`STACK_NET.162`; with `auth` on, the stack's own
proxy `STACK_NET.2`). That address must not change when the front door is recreated: pin it in the front door's own
compose file (`ipv4_address` on that network, an address far from the ones Docker hands out first; older Docker
engines take one only on a network whose `ipam` names its subnet). `SUSLIK_TRUSTED_PROXIES` takes names, so the front
door's name on that network is enough there.

The meetings service (module `meetings`) has the same kind of settings:

| Setting | What it does | Empty |
|---|---|---|
| `MEETINGS_DATA_HOST_DIR`, `MEETINGS_MODELS_HOST_DIR` | its data and speaker models | `MEETING_SYNC_DATA/data`, `MEETING_SYNC_DATA/models` |
| `MEETINGS_TIMELINE_HOST_DIR` | the Google Timeline export, read-only at `/timeline` | not mounted |
| `MEETINGS_OWNER_VOICE_HOST_DIR` | the owner's voice notes to the bot, read-only at `/owner-voice` | not mounted |
| `MEETINGS_OPENCLAW_STATE_HOST_DIR` | the assistant's OpenClaw state, read-only: summaries on the owner's Claude subscription first | the API key only |
| `MEETINGS_HOST_PORT` | the service on `127.0.0.1:<port>`, for the host's own proxy (phone uploads) | nothing published |
| `MEETINGS_OWNER_NAME`, `MEETINGS_OWNER_ALIASES` | How meeting notes name the owner, when not as `OWNER_NAME` / `OWNER_ALIASES` (the first name only, say) | `OWNER_NAME`, `OWNER_ALIASES` |
| `MEETINGS_FIREFLIES_POLL_S`, `MEETINGS_FIREFLIES_GRACE_MIN`, `MEETINGS_TELEGRAM_MAX_AGE_DAYS` | Fireflies' timing; the age past which a recording skips Telegram | 900 s, 60 min, 3 days |
| `MEETINGS_FIREFLIES_SINCE`, `MEETINGS_FIREFLIES_MAX_PER_POLL` | Fireflies' import window (an ISO date: an earlier one backfills) and imports per poll | the importer's first run, 5 |

The server reaches the meetings service at `SUSLIK_MEETINGS_URL` (`http://meeting-sync:8000`, on `suslik`).

`MEETING_SYNC_DATA` is the meetings service's data folder for the host jobs and the backup, but the compose
file mounts `MEETING_SYNC_DATA/data` as the service's data. A host whose `MEETING_SYNC_DATA` is the data folder
itself sets `MEETINGS_DATA_HOST_DIR` to it and `MEETINGS_MODELS_HOST_DIR` to its models.

A network and the host folders are not something compose can leave out by an empty value, so each lives in a
file of its own, `stack/optional/<module>/<SETTING>.yml`, which `scripts/stack` adds only while the module is
on and that setting is set. The Docker proxy refuses a container on a network outside the project and a folder
outside its roots (`PROJECT_ROOT`, the assistant's home, `VAULT_HOST_DIR`, `DATA_DIR`), so on such a host the
apps cannot recreate the server (a key change in Settings ▸ Secrets says Docker refused);
`scripts/stack up -d suslik-gateway` on the host does.

## Hosts outside the stack

`suslik/deploy/deploy.sh` remains the way to run the same server on a host that does not use this
stack.

Not checked: push notifications through Google.

### Personal Proton Pass

`PROTON_PASS_ADDON_DIR` adds [Proton Pass](logins.md#connect-from-suslik-on-a-packaged-server)
to Secrets for signed-in owners. An enrolled device is required to change access.
