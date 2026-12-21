# Architecture

How Suslik fits together: the server and what it runs, how data moves, how a new user gets a
server, the apps, releases and CI. Details live in the pages this one links to.

Suslik is three repositories:

| Repository | What |
|---|---|
| `jagajaga/suslik` (this one) | the server: the assistant stack (`stack/compose.yml`), the Suslik apps' gateway (`suslik/`), the meetings server (`suslik/meetings/`), the setup page (`setup/`) and the installer |
| `jagajaga/suslik-android` | the Android app |
| `jagajaga/suslik-mac` | the macOS app |

## Components

One compose project, `stack/compose.yml`, started through `scripts/stack`. Core services always
run; every module is a compose profile ([PACKAGING.md](PACKAGING.md), [INSTALL.md](INSTALL.md)).

```mermaid
flowchart LR
  apps["Suslik apps<br/>(Android, Mac)"] -->|HTTPS + WebSocket| pe["public-edge<br/>(Caddy)"]
  tg["Telegram<br/>(optional)"] <--> oc
  pe --> sg["suslik-gateway"]
  pe --> ss["setup-status"]
  sg -->|WebSocket| oc["openclaw-gateway<br/>(the assistant)"]
  oc --> model["model provider"]
  oc -->|MCP| gm["graphiti-mcp"]
  oc -->|MCP| gt["graph-tools"]
  sg --> gt
  sg --> ms["meeting-sync<br/>(meetings server)"]
  gm --> mg[("Memgraph")]
  gt --> mg
  gm --> emb["embedder<br/>(voyage-4-nano)"]
  gt --> emb
  gm --> llm["extraction model<br/>(Anthropic or OpenAI,<br/>or the Claude subscription)"]
  sched["scheduler"] -->|starts| feed["importers and feeders"]
  sched --> dp["docker-proxy"]
  feed --> vault[("vault<br/>(Markdown)")]
  feed --> gm
  oc --> vault
  ms --> vault
```

| Component | Service(s) | Role |
|---|---|---|
| Assistant | `openclaw-gateway` | the [OpenClaw] gateway with this repository's skills (`openclaw/skills/`). Talks to the model provider, reads and writes the vault, uses the graph through MCP. Telegram is one optional channel to it; the Suslik apps are the other |
| Suslik gateway | `suslik-gateway` (profile `suslik`) | the apps' server, Node 24 with SQLite: sign-in, pairing, chats as OpenClaw sessions, live streaming, files, inbox, notes, meetings and graph views, app updates. On its own internal network `suslik`, shared only with the assistant, the graph tools and the meetings server. Design: [suslik/docs/ARCHITECTURE.md](../suslik/docs/ARCHITECTURE.md), API: [suslik/docs/API.md](../suslik/docs/API.md) |
| Public edge | `public-edge`, `setup-status` (profile `public`) | the only service open to the internet: Caddy with an HTTPS name of the form `<prefix>-<ip>.sslip.io` (or `nip.io`; the prefix is the install's own, so a reused address does not share a certificate name), serving the Suslik gateway and `/setup/*`. `setup-status` answers `GET /setup/status`, which the setup page polls |
| Graph | `memgraph`, `graphiti-mcp`, `graph-tools`, `graphiti-proxy`, `graph-tools-proxy` | the knowledge graph. Memgraph is the database. `graphiti-mcp` is graphiti's MCP server with graphiti-core patched to drive Memgraph (`graphiti/memgraph/`); it extracts facts with the AI provider's model. `graph-tools` serves people, evidence and graph queries. The two Caddy proxies are the only way in from the assistant's network. The `neo4j` Python package and the `NEO4J_*` settings are only the Bolt client and its names: no Neo4j server runs. Details: [MEMGRAPH.md](MEMGRAPH.md); how the assistant remembers and answers: [MEMORY.md](MEMORY.md) |
| Connector sandbox | `cx-egress` (profile `suslik`), network `cx-sandbox` | every connector run (`scripts/connectors_run.py`, started by the scheduler's `connectors` job or `suslik-connect`) is a fresh container of the scheduler image on `cx-sandbox`, an internal network (`STACK_NET`.128/28) whose only peer is `cx-egress`, a small CONNECT-only proxy on `cx-sandbox` and `egress` that allows each run only its definition's domains. The orchestrator talks to Docker through `docker-proxy`, whose policy refuses any sandbox that is not exactly the specified one. The rules are in [SECURITY.md](SECURITY.md) |
| Embedder | `embedder` | the graph's only embedder: voyage-4-nano (Apache-2.0, revision pinned, weights in the image) on the CPU at 1024 dimensions, behind an OpenAI-compatible `/v1/embeddings`. No network but the internal graph one, about 2 GB of memory. Search reranking is a passthrough |
| Scheduler | `scheduler`, `docker-proxy` | runs every periodic job of `config/jobs.toml` (importers, feeders, health, snapshots, update checks) and reaches Docker only through a filtering socket proxy |
| Importers and feeders | `telegram-backup`, `whatsapp-importer`, `gmail-importer/`, `graphiti-feeder`, `notes-feeder`, `meetings-feeder`, `gmail-feeder` | run-on-demand containers (profiles `jobs`, `feeder`): importers write the vault; feeders read the vault and write the graph |
| Meetings | `meeting-sync` (profile `meetings`) | the meetings server, built from `suslik/meetings/server`: uploads, transcription with speaker separation, summaries, meeting notes into the vault. The gateway proxies it to the apps at `/api/v1/meetings/*` ([suslik/meetings/README.md](../suslik/meetings/README.md)) |
| Telegram backup | `telegram-backup` (module `telegram`) | the owner's Telegram history into the vault, daily ([modules/telegram.md](modules/telegram.md)) |
| Web panel | `edge` (Caddy), `secrets-panel`, `graph-ui`, `authelia` (profiles `auth`, `authelia`) | on `127.0.0.1` behind a password, or a domain with a login portal and TOTP |
| Tailscale | `ts-openclaw` (profile `tailnet`) | the assistant's browser leaves through your exit node ([modules/tailnet.md](modules/tailnet.md)). Separately, the Mac app's local mode publishes its server through Tailscale Funnel |
| Other modules | `couchdb` and `bridge` (`sync`), `media-proxy` (`media`), `google-actions` (`google`), `selfadmin`, `backup` | see [the module pages](modules/) |

### Every service

Generated from `stack/compose.yml` by `scripts/docs_check.py --write`; CI fails when it is out of date.
"core" services always run; the others belong to the profile named (a module, or `feeder` and `jobs`
for containers the scheduler starts).

<!-- generated:services -->
| Service | Profile | Networks |
|---|---|---|
| `openclaw-gateway` | core | gateway, mcp, browser, suslik |
| `memgraph` | core | graph |
| `graphiti-mcp` | core | graph, egress |
| `graphiti-proxy` | core | graph, mcp |
| `graph-tools` | core | graph, suslik |
| `embedder` | `embedder` | graph |
| `graph-tools-proxy` | core | graph, mcp |
| `scheduler` | core | egress, control, addonmail |
| `docker-proxy` | core | control |
| `edge` | `auth` | gateway, edge |
| `public-edge` | `public` | public, desk-public |
| `setup-status` | `public` | public |
| `authelia` | `authelia` | edge |
| `secrets-panel` | `auth` | edge |
| `graph-ui` | `auth` | graph, edge, egress |
| `couchdb` | `sync` | sync, edge |
| `bridge` | `sync` | sync |
| `media-proxy` | `media` | edge, egress |
| `meeting-sync` | `meetings` | edge, egress, suslik |
| `suslik-gateway` | `suslik` | suslik, public, connect, desk |
| `suslik-connect` | `suslik` | connect, control, egress, addonmail |
| `cx-egress` | `suslik` | cx-sandbox, egress |
| `fed-signer` | `federation` | — |
| `federation` | `federation` | desk, desk-public |
| `connectors-proxy` | `suslik` | mcp |
| `desk-gate` | `circles` | desk-public, desk-core |
| `desk-core` | `circles` | desk, desk-core, desk-llm |
| `desk-llm` | `circles` | desk-llm |
| `desk-llm-proxy` | `circles` | desk-llm |
| `desk-egress` | `circles` | desk-public, desk-llm, egress |
| `desk-export` | `jobs` | graph |
| `day-signer` | `circles` | — |
| `ts-openclaw` | `tailnet` | browser |
| `google-actions` | `google` | mcp, egress, contacts, addonmail |
| `browser-helper` | `selfadmin` | — |
| `selfadmin` | `selfadmin` | egress, control |
| `telegram-backup` | `jobs` | egress, contacts |
| `whatsapp-importer` | `jobs` | egress |
| `media-upload` | `jobs` | egress |
| `backup` | `jobs` | egress |
| `memgraph-restore` | `jobs` | — |
| `graphiti-feeder` | `feeder` | graph, egress |
| `notes-feeder` | `feeder` | graph, egress |
| `meetings-feeder` | `feeder` | graph, egress |
| `connectors-feeder` | `feeder` | graph, egress |
| `contour-label` | `feeder` | graph, egress |
| `trip-detect` | `feeder` | graph, egress |
| `gmail-feeder` | `feeder` | graph, egress |
| `whatsapp-feeder` | `feeder` | graph, egress |
| `maps-feeder` | `feeder` | graph, egress |
| `keyring` | `feeder` | — |
| `contour-seal` | `feeder` | graph |
<!-- /generated:services -->

### The graph in detail

- **State.** `GRAPH_STATE` (`config/instance.env`, set by the installer, passed to the gateway as
  `graph_state`) is `on`, `off-no-openai-key` (no key the extraction model can use) or
  `off-small-machine` (below about 3.8 GB of memory: the embedder is left out and the graph is off;
  the rest runs). graphiti-mcp (what the assistant saves while chatting) and the importers' feeders extract
  with an Anthropic or OpenAI API key, or on a Claude subscription under one weekly share
  (`graphiti-feeder/subscription_cap.py`), so a subscription install has the graph on with no key. On the
  subscription graphiti-mcp keeps each save on disk (`graphiti_memgraph/pending.py`) until it is in the graph,
  and holds it while the share or the 0.95 hard stop does, until the weekly reset.
- **The memory import.** Connecting Telegram, WhatsApp or mail starts reading their whole history into the
  graph, under the owner's cap (`MEMORY_IMPORT_CAP`: dollars a day or a month, or a share of the week;
  `scripts/memory_import.py`). The `memory-import` job counts, with the feeders' dry runs, what is left and
  what their watermarks say is in the graph already, and keeps the last count; the apps show it from
  `GET /api/v1/memory-import`, which serves that count as it is.
- **Thresholds** tuned for voyage-4-nano's cosines: near-duplicate detection 0.94
  (`graphiti-feeder/fastpath.py`), fact merge 0.90 (`graphiti-feeder/consolidate.py`),
  cross-language topic merge 0.97 (`graph-tools/evidence.py`).
- **Search on Memgraph** (`graphiti/memgraph/graphiti_memgraph/search.py`): LIMIT is applied before
  the projection, so vectors are not copied for rows that are dropped; `MG_MAX_K` (default 10000)
  caps a vector search's K, and every vector query runs under its own memory limit,
  `MG_QUERY_MEMORY_MB` (default 256).
- **Migrations.** A graph whose vectors came from another model is re-embedded with
  `scripts/graph_reembed.py` (export, embed, swap, fill, verify; resumable, with a rollback). The
  installer refuses an install that still carries `EMBEDDING_*` settings for another embedder until
  they are removed, after the re-embed.

## Data flow

1. **A message.** The app sends it to the Suslik gateway over HTTPS. The gateway hands it to the
   assistant as an OpenClaw session turn and streams the reply back over its WebSocket. With
   Telegram connected, each app chat is also mirrored to a topic of the bot chat.
2. **An answer.** The assistant sends the message and whatever it pulls in (notes, graph facts,
   web pages, tool output) to the model provider. That is the main place data leaves the server.
3. **Memory.** When the assistant stores a memory or a feeder runs, `graphiti-mcp` sends the text
   to the extraction model and stores entities and facts in Memgraph. Every embedding is made on the
   server by the `embedder` and goes nowhere else.
4. **Imports.** Scheduled importers (Telegram, WhatsApp, Gmail, calendar, meetings) write
   Markdown into the vault; feeders turn the vault into graph episodes.
5. **Meetings.** The apps upload recordings to `meeting-sync` through the gateway; its notes land
   in the vault and from there in the graph.

Who receives what, row by row: [the README's data-flow table](../README.md#data-flow-and-privacy).
Threat model: [SECURITY.md](SECURITY.md).

## Setup flow

A static page (`setup/`, one self-contained HTML file built by `setup/build.mjs`) takes a new user
from nothing to a running server. It has no backend of the project's own. Three paths, all ending
on the same done screen:

| Path | What happens |
|---|---|
| Cloud | the page creates a server at Hetzner or DigitalOcean through their APIs, from the browser, with the user's own token. Any other provider: the page shows a cloud-init script to paste |
| Linux | one command, `curl -fsSLo suslik-setup.sh …/setup.sh && echo '<sha256>  suslik-setup.sh' \| sha256sum -c - && sudo sh suslik-setup.sh <setup code>`, on a machine the user has |
| Mac | the Mac app runs the server locally in a Colima VM and makes it reachable over HTTPS through Tailscale Funnel |

- **The gate.** The only code on the page that can send anything is a state machine written in
  Lean 4 and compiled to WebAssembly (`setup/gate/`). Its properties are Lean theorems, re-checked on
  every build ([setup/gate/README.md](../setup/gate/README.md)).
- **CSP.** The page carries a hash-pinned Content-Security-Policy whose `connect-src` is generated
  from the gate's allowlist: the Hetzner and DigitalOcean APIs, the new server's `<ip>.sslip.io` or
  `<ip>.nip.io` address, the services whose keys the page checks before use (Anthropic, OpenAI,
  ElevenLabs, Fireflies: each key only to its own) and ntfy.sh, through which the Linux
  command reports the machine's address, signed with the setup code. The page says: "Your keys can go
  only to your cloud provider, your new server and, to be checked, the service each key is for: the one
  part of this page that sends anything is a gate whose rules are proven in Lean."
- **On the server.** `setup.sh` installs Docker if needed, downloads the release tarball (checked
  against a checksum baked into the script) and hands over to `scripts/setup_boot.py`. That driver
  gets a certificate, installs the stack from the answers, waits for the services, signs in to a
  subscription when one was chosen, creates the owner and a pairing code, and reports each step on
  `GET /setup/status`.
- **AI access.** Anthropic API key (the default), OpenAI API key, or "Sign in with Claude"
  (Pro/Max), which comes with a warning that subscription sign-in is not an officially supported way
  for other apps to use these plans. ChatGPT sign-in is hidden at launch. A monthly spend limit can
  be set; the gateway warns before it is reached.
- **Telegram is optional.** The setup asks for no bot token; the first conversation happens in the
  apps.
- **Pairing.** The done screen shows a QR code that the phone's camera opens:
  `https://<server>/pair?code=…`, a landing page on the user's own server that hands over to the app
  with `suslik://pair?server=…&code=…`. On a Mac the same link opens the app. There is no field to
  type a code into; `./install module login suslik` prints fresh links ([modules/suslik.md](modules/suslik.md)).
  A code lasts 15 minutes and works once per device.
- **Public client configuration.** The server serves `/.well-known/assetlinks.json` with the Android
  release certificate (for app links and passkeys). The Android app's Firebase client configuration
  (`google-services.json`) is public by design.

The Linux installer without the page, `./install`, does the same on a machine you already
administer: [INSTALL.md](INSTALL.md).

## Clients

| App | Repository | Built and shipped |
|---|---|---|
| Android | `jagajaga/suslik-android` (Telegram X's interface over a pure-Java engine that speaks the gateway's API) | CI builds and tests the APK and publishes it as a GitHub release; every server takes the newest release from there for in-app updates (`suslik/src/app-releases.js`) |
| Mac | `jagajaga/suslik-mac` (native SwiftUI) | CI tests, bundles, signs and publishes the app as a GitHub release; every server builds its own Sparkle appcast from those releases |

Both apps sign in to a Suslik gateway, have the same features or say why not (`suslik/features.yml`,
[suslik/docs/FEATURES.md](../suslik/docs/FEATURES.md)), and run a demo mode with an invented cast.

## Releases

- `release-draft.yml`, by hand, builds every asset of a release exactly once: it re-checks the
  gate's proofs and builds the gate, the setup page (`suslik-setup.html`), the server tarball
  (`suslik-<version>.tar.gz`), `setup.sh` and `SHA256SUMS`, checks that the release holds exactly
  what `SHA256SUMS` lists, and publishes a pre-release or leaves a draft for review.
- Setup pre-releases are tagged `v0.9.0-setup.N`.
- `release.yml`, on a tag, only writes the release notes from the commit subjects; it never uploads
  or replaces an asset.
- `images.yml` builds and scans every image for amd64 and arm64, and publishes only for a release
  tag when the repository variable `PUBLISH_IMAGES` is `true`. An upstream build reuses the digest
  of every image whose inputs did not change (`scripts/image_reuse.py`, `images.inputs`).
- Before the repositories go public, five independent privacy audits in a row must come back clean
  on the same frozen state (`scripts/audit/ledger.py` counts them). The auditors read and judge;
  there is no list of words to search for.

## CI

- **Where.** Every job of this repository and of the Android app runs on self-hosted runners on the
  project's Linux CI build server (label `suslik-linux`: 20 runners for this repository, 4 for the
  Android app). The Mac app's CI runs on the project's Mac builder (labels `suslik-light`, `suslik-pr`, `suslik-main`). No
  GitHub-hosted runners while the repositories are private, and no self-hosted job runs for a fork's
  pull request (`scripts/check_workflows.py`).
- **One check.** A pull request waits for one required check, **CI verdict**: the gate (the fast tier: lint, guards,
  every unit test but the mutant files, and the changed sources' short mutant files, in about three minutes), which
  every push to a pull request, `main` and `experimental` runs. Everything else (both Pythons, every mutant, the
  images, the install, the browsers) runs nightly per branch as the full tier ("full verdict"), or on a pull request
  given the label `full-ci` by hand. `scripts/ci-changes.py` picks the jobs from the files a change touches.
- **Isolation on shared runners.** Each job keeps its buildx builder, virtualenv, pip cache,
  Playwright browsers, elan and zbar in its own `RUNNER_TEMP`, never in the runners' shared home;
  `tests/test_workflows.py` and `tests/test_ci_containers.py` fail when a workflow does otherwise.
  Containers are named by run and nothing is pruned.
- **Compose.** `make compose` checks every profile alone, every pair and every set but one (106
  sets for 13 profiles); `COMPOSE_ALL=1` checks every combination.
- **Image pulls.** The install test pulls Docker Hub images through a pull-through mirror, so a run
  does not hit Docker Hub's limits.
- **Setup end to end.** `setup-e2e.yml` runs the setup page for real against a dedicated Hetzner
  project (the harness refuses any project without the marker key `suslik-e2e-project-marker`),
  through the `setup-e2e` environment, which only `main` can use; `setup-e2e-sweep.yml` deletes
  leftovers every two hours. A real run keeps no trace, video or screenshot, and secrets are masked
  in its log. The input `E2E_AI_PROVIDER` picks the assistant's chat provider on the servers it sets
  up: `openai` (the default, scheduled runs included; the key `E2E_OPENAI_API_KEY`) or `anthropic`
  (`E2E_ANTHROPIC_API_KEY`). Only the chosen provider's key is required; the graph's embedder is
  voyage-4-nano either way. A run takes the scenarios `cloud`, `linux` and `cloud-failure` (a key the
  provider refuses: no "Try again", delete the server, "Start again"); `linux-key-refused` runs only
  when named (one more machine): the Linux path with a refused key, then "Change answers" with the
  run's own provider and key, through to done. The harness is in `tests/setup-e2e/`. The Mac app's
  local setup has its own end-to-end run on the Mac builder, with the same provider switch.
- **Dependencies.** Dependabot groups minor and patch updates; a bump's licence file is regenerated
  by `dependabot-licences.yml`. Majors of `neo4j` (the Bolt client) and `mcp` are ignored. The
  images stay on Python 3.12 until onnxruntime ships wheels for 3.15; Node stays on 24.

- **Docs.** `scripts/docs_check.py`, run by the unit tests, fails when a generated table here
  differs from the code, a relative link or `#anchor` does not resolve, a repository path in
  backticks does not exist, or a `scripts/dev` command or `make` target named in a document does not
  exist. `python3 scripts/docs_check.py --write` regenerates the tables.

Every workflow, generated from its header comment and triggers:

<!-- generated:workflows -->
| Workflow | Triggers | What |
|---|---|---|
| `cancel-closed-full.yml` | pull_request | The same for the full tier's group of test.yml ("-full": a label or ready for review; see test.yml's concurrency): a workflow is in one group, so each tier's group has its own cancelling run … |
| `cancel-closed.yml` | pull_request | A pull request that is merged or closed stops its CI at once. |
| `circles-e2e.yml` | push, workflow_dispatch | The circles front desk end to end, on the CI server (tests/e2e/circles_run.py): the real images from this checkout, compose's own front-desk services with the run's override … |
| `cla.yml` | issue_comment | The contributor licence agreement check (CLA.md; how it works for a contributor: CONTRIBUTING.md). |
| `dependabot-licences.yml` | pull_request | THIRD_PARTY_LICENSES.md records the version of every pinned component, so a Dependabot bump fails tests/test_third_party_licenses.py until the file is regenerated. |
| `experimental.yml` | workflow_run, schedule, workflow_dispatch | The experimental channel (docs/CHANNELS.md): the branch `experimental` is main plus the features under trial. |
| `federation.yml` | workflow_call, workflow_dispatch | Suslik-to-Suslik over MLS (federation/): its lints and tests, RFC 9420's vectors, two Susliks end to end. |
| `full-ci.yml` | pull_request | Run the optional full suite when someone adds the full-ci label to a pull request. |
| `images.yml` | push, schedule, workflow_dispatch, workflow_call | Build every image the stack builds, for linux/amd64 and linux/arm64, scan it, and — only for a full release — publish it. |
| `install.yml` | workflow_call, push, workflow_dispatch | The from-scratch install test (scripts/e2e-install-test.sh): a nested Docker daemon with nothing from the runner, the tree as a stranger would clone it, stand-ins for Telegram and the model, … |
| `janitor.yml` | schedule, workflow_dispatch | The build server's janitor (scripts/ci-janitor.sh): what this repository's CI left on the box's shared Docker daemon, by its label suslik.ci, older than 6 hours; and a red run when the daemon's disk … |
| `promote.yml` | workflow_dispatch | Promote to stable (docs/UPDATES.md "Channels"): the one action that changes the stable channel. |
| `release-draft.yml` | workflow_dispatch, workflow_call | Build the setup assets of a release, once (contract §6), by hand. |
| `release.yml` | push | A release: push a tag `vX.Y.Z` and this writes the GitHub release — "What's new" for people, then a changelog from the conventional commit subjects since the previous tag (scripts/changelog.py) and a … |
| `setup-e2e-sweep.yml` | schedule, workflow_dispatch | Backstop for setup-e2e: deletes whatever is left in the dedicated test project (servers, keys) and every `v*-e2e.*` pre-release older than the limit, in case a run was killed before its own cleanup. |
| `setup-e2e.yml` | schedule, workflow_dispatch | The real end-to-end run of the setup page: creates servers in the dedicated test project, runs the whole flow headless, and deletes everything, however the run ends (the last step runs … |
| `setup.yml` | workflow_call, workflow_dispatch | The setup page (setup/) and its gate (setup/gate/): the gate's Lean proofs are re-checked, its WebAssembly module is built, and the page is built and tested on every change under setup/. |
| `suslik.yml` | workflow_call, workflow_dispatch | The Suslik server (suslik/): the gateway's tests and image build, and the meetings service's suite. |
| `test.yml` | push, pull_request, workflow_call, workflow_dispatch, schedule | Every pull request and push to main: one run, one verdict (the job "CI verdict", the 3-minute gate, which is the only check a merge needs to wait for; the full tier's verdict is "full verdict"). |
<!-- /generated:workflows -->

Commands, pins and the jobs of each workflow: [DEVELOPMENT.md](DEVELOPMENT.md).

[OpenClaw]: https://github.com/openclaw/openclaw
