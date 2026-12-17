# suslik

A personal assistant that runs on your own server, talks to you in the Suslik apps (Android,
Mac and iPhone; the iPhone app is in TestFlight beta, by invite) and, if you like, on Telegram, and remembers your life: chats, mail, calendar,
contacts, meetings and notes. Everything it imports is kept as plain Markdown in an
Obsidian-compatible vault and as a knowledge graph it can reason over. One page or one command
sets it up; every piece of data is a file you can read, every periodic job
is a line in one manifest, and the defaults are the cautious ones.

> **Status: pre-release.** The core installs and runs from scratch. Most modules are
> experimental and say exactly what has been proven. Free software under the GNU AGPL
> version 3 only, with commercial licences available ([Licence](#licence)).

## What you get on day one

From the setup page (a cloud server, your own Linux machine, or your Mac), or after `./install`
and a few questions:

- **An assistant** ([OpenClaw] gateway) that answers only you, in the Suslik apps and optionally
  on Telegram, with tools: search
  the vault, query and extend the knowledge graph, capture notes, browse, search the web.
- **A vault**: a directory of Markdown that survives this software. It starts empty; the
  assistant writes notes into it and the importers fill it.
- **A knowledge graph** ([Memgraph] + [Graphiti]): people, places, events and how they changed
  over time, with a people registry on top.
- **Operations**: a scheduler, a health monitor that messages you when something breaks,
  update checks, hourly vault snapshots.
- **A web panel** on `127.0.0.1` behind a generated password: the gateway's control UI, a
  form to change secrets, the people panel.

Later, as modules: your Telegram and WhatsApp history, Gmail, Google Calendar and Contacts,
Google Maps Timeline, a morning brief and promise tracking, vault sync to your devices,
encrypted backups.

## Architecture

```
 Suslik apps ──HTTPS──> public edge (Caddy) ──> Suslik gateway ──> assistant (OpenClaw) ──> model provider
 Telegram (optional) <─────────────────────────────────────────────>    │
                                                                         │ MCP
 importers, feeders ──> vault (Markdown)      graph-tools, graphiti ─────┘
 (scheduler)                                   │              │
                                            Memgraph      embedder (voyage-4-nano, local)
```

One compose project (`stack/compose.yml`), started through `scripts/stack`. Core is the
assistant, the graph (Memgraph, graphiti's MCP server, the graph tools, their proxies and the
local embedder), the scheduler and its socket proxy. Everything else is a module you switch on,
the Suslik apps' gateway included (`suslik`, public over HTTPS when `SUSLIK_PUBLIC_NAME` is set).
Components, data flow, setup, apps, releases and CI: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
Design notes: [docs/PACKAGING.md](docs/PACKAGING.md).

## Modules

**works** = installs and passes the from-scratch install test (which uses stand-ins for
Telegram and the model). **experimental** = works end to end, not yet tested widely; what has
been proven on a new install is in the last column and on the module's page.
**not available** = cannot be installed from this tree.

| Module | Adds | Needs from you | Status | Proven on a new install |
|---|---|---|---|---|
| core | assistant, graph, vault, scheduler, health | one model key (a Telegram bot token is optional) | **works** | install, health, exposure, owner-only replies, core jobs |
| [`suslik`](docs/modules/suslik.md) | the Suslik apps' server: chats, inbox, pairing, notes, meetings and graph views in the apps; public over HTTPS when `SUSLIK_PUBLIC_NAME` is set | nothing (the setup page sets the name) | experimental | pairing and the gateway; Google push is off on self-built servers |
| [`auth`](docs/modules/auth.md) | web panel; local password, or a domain with a login portal and TOTP | nothing (a domain for domain mode) | **works** | both modes, with a test certificate |
| [`sync`](docs/modules/sync.md) | the vault on your phone and laptop (Obsidian LiveSync); **requires upstream licence, build-from-source at your own discretion** | the plugin on each device | experimental | the server side |
| [`media`](docs/modules/media.md) | encrypted store for attachments, signed links | back up two keys | experimental | the store; not serving |
| [`gmail`, `calendar`](docs/modules/google.md) | mail, calendar and contacts into the vault; the assistant reads and triages mail and creates drafts and events through a service that keeps the credentials away from it | a Google OAuth client, one consent per account | experimental | the service; no real account |
| [`telegram`](docs/modules/telegram.md) | your full Telegram history, daily | sign in as a linked device; your own Telegram application id (my.telegram.org) | **experimental**: the sign-in and the export need a real account and are untested; rendering, encrypted media and the vault are proven from a synthetic export |
| [`whatsapp`](docs/modules/whatsapp.md) | your WhatsApp history from its Drive backup | the 64-character backup key, a Google sign-in | **experimental**: the download from Google Drive needs a real backup and is untested; decrypting with the key, daily increments, encrypted media and the vault are proven from a synthetic backup |
| [`connectors`](docs/modules/connectors.md) | bring a source of your own (Oura, Garmin, a weather service) in as notes the assistant can learn from, from a sandbox with enforced egress and sealed secrets | an OAuth app or a token for the source | experimental | the engine, the sandbox and the vault against stand-ins; no real account |
| [`people`](docs/modules/people.md) | People notes and "same person?" questions | — | **proven** on synthetic sources |
| [`proactive`](docs/modules/proactive.md) | morning brief, promises, nudges | — | **proven** on synthetic sources with a stand-in for the model |
| [`tailnet`](docs/modules/tailnet.md) | the assistant's browser through your Tailscale exit node | a tailnet | experimental | nothing |
| [`backup`](docs/modules/backup.md) | nightly encrypted backup with restore test | any rclone remote (or a directory to try it) | **proven** with a directory target; a remote of your own is rclone's part and untested |
| [`selfadmin`](docs/modules/selfadmin.md) | the assistant inspects its installation and, with your approval each time, changes it | an authenticator app | experimental, off by default | wiring only |
| [`logins`](docs/modules/logins.md) | sign-ins with your password manager's saved logins (filled by the host, never shown to the assistant) and Pay / Book only after your code each time; the `concierge` skill does tasks end to end. Proton Pass; others can be added ([docs/LOGIN_PROVIDERS.md](docs/LOGIN_PROVIDERS.md)) | Proton Pass Plus or a bundle with a `Bot` vault; module `selfadmin` | experimental, off by default | wiring only; proven end to end with fake password managers and a test site |
| [`circles`](docs/modules/circles.md) | the front desk: people you invite ask through a page with a passkey; an answer leaves only after the rules you signed in the app | module `suslik`, the hardened layout, a host name of its own for the page, a model key | experimental, off by default | passkeys and the page in Chromium with a virtual authenticator; the gate against stand-ins |
| [`meetings`](docs/modules/meetings.md) | recordings into meeting notes | Suslik's meetings server (built from `suslik/meetings/server`), ElevenLabs and Anthropic keys, a recorder app | **experimental** | the server's own tests run in the `suslik` workflow; never run by the install test. Not in a release's images yet: added in a terminal only, never from the apps of a server made by the setup page |
| [`federation`](docs/modules/federation.md) | Suslik to Suslik: a Suslik you connect to asks yours and gets only the answers you approve, end to end encrypted (MLS); the root key stays in fed-signer, which has no network | module `circles`; the other owner's Suslik, paired by QR code or safety number | **experimental**, off by default | never run by the install test; two Susliks end to end, RFC 9420's vectors and the adversarial cases run in the `federation` workflow |
| [Maps Timeline](docs/modules/timeline.md) | places, trips, days and tracks from your Google location history (three scripts, run by hand) | a Takeout or a device export | **experimental**: runs on a synthetic export in both formats; real exports vary |

No live accounts yet? Import a Telegram Desktop export or a WhatsApp "Export chat" file and
try the system on that: [docs/VAULT_FORMAT.md](docs/VAULT_FORMAT.md).

## Requirements

| | Minimum | Comfortable |
|---|---|---|
| Machine | Linux x86-64, 2 CPU, **4 GB RAM** (2 GB starts, without the browser), 20 GB disk | 8 GB RAM, 40 GB+ |
| Software | Docker 24+ with Compose v2.20+, Python 3.9+, git, bash | |
| User | the user with id 1000, in the `docker` group — or root | |
| Accounts | **one** model key; a Telegram bot token (free, from @BotFather) only if you want Telegram | Anthropic + OpenAI keys |

| Key | Needed for |
|---|---|
| `ANTHROPIC_API_KEY` | the assistant (default model), proactive jobs, the people panel |
| `OPENAI_API_KEY` | optional: the graph's fact extraction when OpenAI is the AI provider, or on a Claude subscription what the assistant saves while you chat (off the weekly share); voice-note transcription; chat pictures. Can also run the assistant (`BOT_MODEL=openai/<model>`) |
| `BOT_LLM_BASE_URL` + `BOT_LLM_API_KEY` | the assistant on any OpenAI-compatible endpoint (a local model) instead |
| `DEEPSEEK_API_KEY` | optional cheaper extraction for the bulk importers (`GRAPH_LLM_*`) |
| `ELEVENLABS_API_KEY` | optional: voice notes with speaker separation |

With only an Anthropic key everything works, graph memory included: Claude extracts the facts
and the graph's embedder (voyage-4-nano) runs on this machine, about 2 GB of memory. Below about
3.8 GB of memory (a 4 GB machine is enough) the graph is off and the rest works. On a Claude
Pro or Max subscription the assistant and graph memory run on the subscription: what the assistant saves
while you chat and the memory import (chats and mail into the graph), together under one weekly share. An
OpenAI key is optional there: with it, chat saves are read on OpenAI instead (a few cents), so they take
nothing from the week and never wait for its reset, and chats get drawn pictures. The proactive jobs'
written briefs and the people panel's nickname suggestions need an Anthropic key.

## Quick start

The easiest way is the setup page, <https://jagajaga.me/suslik/setup>: each version's own
`suslik-setup.html`, served as released and checked against the release's `SHA256SUMS`. It creates a
cloud server (Hetzner or DigitalOcean) from your browser, gives you one command for a Linux machine
you have, or hands over to the Mac app, and ends with a QR code that pairs your phone. How it
works: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#setup-flow). A server it set up is updated to a newer
release by that release's `setup.sh update`
([docs/INSTALL.md](docs/INSTALL.md#updating-a-server-made-by-the-setup-page)).

By hand, on a Linux machine:

```
git clone <this repository> suslik && cd suslik
./install check          # is this machine ready?
./install                # a few questions, then it builds and starts everything
```

It asks for your name, your time zone, optionally a Telegram bot token and your Telegram id (it
can find it: you message the bot, it prints the id), and the model keys. Ten to twenty minutes
later, mostly downloads, it prints what to do next. Pair an app with
`./install module add suslik` and `./install module login suslik`, or send your bot a message.

Then: `./install module list`, `./install module add <name>`, `./install doctor`.
Full guide: [docs/INSTALL.md](docs/INSTALL.md).

## Data flow and privacy

Your data stays on your server except where a row says otherwise. This project's author
receives nothing: there is no telemetry and no call home.

| Module | Who receives data | What | When | Choose or avoid |
|---|---|---|---|---|
| core: chat in the apps | nobody: the apps talk to your own server | — | — | — |
| core: chat on Telegram | **Telegram** | everything you and the assistant say to each other there, files and voice notes you send it. Bot chats are not end-to-end encrypted | when Telegram is connected | use the apps only |
| core: assistant | **the model provider** — Anthropic by default | your message plus whatever the assistant pulls in to answer: excerpts of notes, chats and mail, graph facts, web pages, tool output | every turn | `BOT_MODEL=openai/<model>`, or a local model: `BOT_LLM_BASE_URL` (any OpenAI-compatible endpoint with tool calls) |
| core: graph memory | **the extraction provider** — Anthropic or OpenAI, as your AI provider, or Anthropic through your Claude subscription. Embeddings are made on this machine (voyage-4-nano) and go nowhere | text sent for fact extraction | when the assistant stores a memory; when importers run | point `GRAPH_LLM_BASE_URL` / `GRAPH_LLM_MODEL` at another endpoint, local ones included. The graph needs one extraction key, `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`, as `GRAPH_MCP_LLM_PROVIDER` says (the installer sets it from the AI provider), or none with `claude-subscription`; without one, or below about 3.8 GB of memory, there is no graph memory and the rest works |
| core: voice notes | **OpenAI**, or **ElevenLabs** if its key is set | the audio | when you send one | send text |
| core: web tools | **the search provider and the sites the browser opens** | queries and page requests, which can contain details of what you asked | when the assistant searches or browses | `BROWSER_ENABLED=off`, search off |
| core: update check | **GitHub, Docker Hub, osv.dev** | which software versions you run | daily | remove the `update-check` job |
| core: app updates | **GitHub** | your server's address, asking for the apps' newest releases (the apps themselves download only from your server) | at start and every 10 minutes | `SUSLIK_APP_RELEASES=off` (your apps then get no updates) |
| `telegram`, `whatsapp`, `gmail`, `meetings` importers | **the extraction endpoint** — DeepSeek in the example settings (`GRAPH_LLM_*`) | the full text of imported chats, mail and meeting notes | each import run | point `GRAPH_LLM_*` at an endpoint you trust or run; or import into the vault only and skip the graph feeders |
| `whatsapp` | **Google Drive** | nothing new: the importer downloads the backup your phone already stores there | each run | — |
| `gmail`, `calendar` | **Google** | nothing new on import; the events and drafts the assistant creates | when you ask | `GOOGLE_MAIL_TOOL=off` removes mail access and keeps events and drafts |
| `gmail` skill | **the assistant's model provider** | the mail the assistant reads | when you ask about your mail — or when an instruction hidden in something it reads does | `GOOGLE_MAIL_TOOL=off` |
| `proactive`, `people`, the people panel in `auth` | **Anthropic** (`PROACTIVE_MODEL`) | chat and meeting excerpts for briefs and promise tracking; names and sample lines for nickname detection | on their schedules; when you use the panel | leave the modules off |
| `media`, `backup` | **your storage provider** (any rclone remote) | ciphertext, sizes and timing. Keys stay on your server | uploads; nightly | a local or self-hosted remote |
| `federation` | **the Susliks you connect to** | the questions you send them and the answers you approve, end to end encrypted; your Suslik's host name and when it talks to them | when you ask or answer | leave the module off |
| `sync` | nobody | the vault travels between your server and your devices | — | — |
| `tailnet` | **Tailscale** (coordination), **your exit node** | connection metadata; the browser's traffic leaves through the node you choose | when the browser is routed | leave the module off |
| `auth` in domain mode | **Let's Encrypt, DNS** | your domain name | certificate issue and renewal | local mode |
| `flight-search` skill | **SerpAPI, Travelpayouts** | the routes and dates you ask about | only if you give it their keys | no keys |

Other people's messages to you are part of your data and take the same paths. That is a
decision you make on their behalf.

## Security model

Nothing listens on a public address unless you turn on domain mode. The bot answers one
Telegram id. Web pages sit behind a password, and a second factor in domain mode. Each
container is on only the networks it needs and holds only its own secrets. The assistant has
no Google credentials (it reaches mail and calendar through a service that cannot send or
delete), no database passwords and no Docker access, and asks before running a shell
command. The one privileged component, the scheduler, reaches Docker through a filter that
confines it to this installation.

**Known limits, stated plainly:**

- **Prompt injection.** An assistant that reads other people's text — a forwarded message, an
  e-mail, a calendar invitation, a web page — can be steered by it. The design aim is that a
  successful injection can do little, not that it cannot happen.
- **What the assistant can do even so:** read the vault and the graph, browse the public web
  (the path by which something it read could leak), write and edit notes, store memories,
  read and archive mail and create drafts and events if you linked Google, and *ask* to run a
  shell command.
- **What it cannot do with the defaults:** send mail, delete it permanently, read any
  credential but its own model key and bot token, reach the databases or Docker, message
  anyone but you, open ports, change its own installation.
- Data on disk is not encrypted by this software; whoever has a shell on the server has
  everything; upstream images are trusted, not audited.

Read [docs/SECURITY.md](docs/SECURITY.md) before putting your mail into this. To report a
vulnerability: [SECURITY.md](SECURITY.md).

## Self-administration

Off by default. With the `selfadmin` module the assistant can look at its own installation
(status, logs, health, pending updates) and ask for changes from a fixed list: run a job,
restart a service, switch a module, change one of a few settings, have you replace a secret,
propose a code change that is tested in a sandbox. Every change waits for your approval,
which is verified on the host with a code from your authenticator app — not by the assistant
and not by the gateway — and can be undone. Threat model and limits:
[docs/SELF_ADMIN.md](docs/SELF_ADMIN.md).

## Backup

The vault is plain files; hourly snapshots (`vault-snapshot`, a local git history) let you
see and undo what the assistant or an importer changed. The `backup` module adds a nightly
[restic] backup of the vault, the graph dump, the settings and the secrets to any [rclone]
remote, encrypted on your server, with a restore test after each run and an alert when either
fails: [docs/modules/backup.md](docs/modules/backup.md). Which files to back up if you do it
yourself: [docs/INSTALL.md §7](docs/INSTALL.md#7-files-the-installer-creates).

## What is proven

`scripts/e2e-install-test.sh` builds this tree, starts a clean nested Docker, runs the
installer without questions against stand-ins for Telegram and the model, and checks: a
healthy core, only loopback exposure, the panel's password, a message from the owner answered
and a stranger's ignored, the scheduler's core jobs on an empty installation, the socket
filter's refusals, a secret change restarting only its reader, and a second installer run
changing nothing. [docs/INSTALL.md §6](docs/INSTALL.md#6-what-the-install-test-proves) lists
exactly what that does and does not show. No real Telegram, model or Google account has been
exercised on a fresh install.

## Layout

| Path | What |
|---|---|
| `install`, `scripts/installer.py` | installer, module switches, doctor |
| `config/instance.example.env`, `config/rules/*.example.json` | every setting and every word list, documented |
| `config/jobs.toml` | every periodic job |
| `stack/` | the compose project, the scheduler, the socket proxy, auth and sync templates |
| `openclaw/` | the assistant's config template and skills |
| `graph-tools/`, `graphiti-feeder/`, `graph-ui/` | graph queries, importers into the graph, people panel |
| `telegram-backup/`, `whatsapp-importer/`, `gmail-importer/` | importers into the vault |
| `proactive/`, `selfadmin/` | briefs, promises, nudges; the self-administration service |
| `suslik/` | the Suslik server: the gateway of the Suslik apps, its meetings service (`suslik/meetings/`), and their own compose project ([suslik/README.md](suslik/README.md)) |
| `graphiti/`, `embedder/` | graphiti's MCP server patched for Memgraph, and the graph's local embedder |
| `setup/`, `scripts/setup.sh.in`, `scripts/setup_boot.py` | the setup page and its Lean gate, the one-command Linux setup, the unattended boot driver |
| `tests/` | unit tests; `tests/setup-e2e/` is the setup page's real end-to-end harness |
| `docs/` | architecture, install guide, security, design, vault format, language support, licensing, module pages |

## Licence

suslik is licensed under the **GNU Affero General Public License, version 3 only**
(`AGPL-3.0-only`, [LICENSE](LICENSE); copyright and licence of every file in
[REUSE.toml](REUSE.toml)). You may use, study, change and share it; if you distribute it, or
let others use a modified version over a network, you must offer them its source under the
same licence.

If those terms do not fit — keeping changes private, embedding it in a closed product,
hosting it for customers without the source offer — **commercial licences** are available
from the copyright holder: [COMMERCIAL.md](COMMERCIAL.md). Third-party components keep their
own licences: [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md), [NOTICE](NOTICE). Why the
project is licensed this way and what each dependency allows: [docs/LICENSING.md](docs/LICENSING.md).

Contributions are welcome under the contributor licence agreement [CLA.md](CLA.md), which
lets the project keep offering both licences: [CONTRIBUTING.md](CONTRIBUTING.md).

Contributing: [CONTRIBUTING.md](CONTRIBUTING.md). English and Russian are the languages the
importers understand today: [docs/LANGUAGE_PACK.md](docs/LANGUAGE_PACK.md).

[OpenClaw]: https://github.com/openclaw/openclaw
[Graphiti]: https://github.com/getzep/graphiti
[Memgraph]: https://github.com/memgraph/memgraph
[restic]: https://restic.net
[rclone]: https://rclone.org
